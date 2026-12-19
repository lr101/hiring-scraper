import { useCallback, useEffect, useRef, useState } from 'react'
import { ApplicationHttpError, applicationRequest, jsonRequest, pollDocumentPdf } from './applicationDocuments'
import {
  copyTextToClipboard,
  handoffDocumentTitle,
  hasCaptchaBlocker,
  isLongAnswer,
  remainingProfileFields,
  safeExternalUrl,
  type HandoffField,
} from './applyHandoff'
import { SkeletonBlock } from './Skeleton'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type LogEntry = { seq: number; kind: 'system' | 'agent' | 'fill' | 'click' | 'upload' | 'guard' | 'email'; text: string; at: number }
type CompanyLimit = {
  blocked: boolean
  reason: string
  same_job: boolean
  company_name: string | null
  source: string
  recent_job_id: number | null
  recent_job_title: string | null
  applied_at: string | null
  allow_after: string | null
  cooldown_days: number
  days_remaining: number | null
  message: string
}
type EmailDraft = {
  to: string
  subject: string
  body: string
  attachments: string[]
  reason?: string
  source?: string
}
type EmailSend = {
  status: 'sending' | 'sent' | 'uncertain' | 'failed'
  to: string
  subject: string
  sent_at?: string | null
  sent_by?: 'agent' | 'user'
  attachments: string[]
  message: string
  sent_copy_folder?: string | null
}
type Session = {
  id: string
  state: 'starting' | 'ready' | 'filling' | 'review' | 'user' | 'failed' | 'closed'
  message: string
  summary: string
  needs_user: string[]
  page_url: string
  page_title: string
  agent_running: boolean
  documents: string[]
  file_request?: string | null
  filenames?: Record<string, string>
  document_labels?: Record<string, string>
  filled_fields?: HandoffField[]
  profile_fields?: HandoffField[]
  smtp_configured?: boolean
  allow_email_send?: boolean
  email_defaults?: { subject: string; body: string }
  email_draft?: EmailDraft | null
  email_send?: EmailSend | null
  viewport: { width: number; height: number }
  log: LogEntry[]
}
type CurrentSessionResponse = {
  session: Session | null
  company_limit?: CompanyLimit | null
  smtp_configured?: boolean
  email_defaults?: { subject: string; body: string }
  email_suggestion?: EmailDraft | null
  documents?: string[]
  filenames?: Record<string, string>
  document_labels?: Record<string, string>
  profile_fields?: HandoffField[]
}

const STATE_LABEL: Record<Session['state'], string> = {
  starting: 'Opening', ready: 'Ready', filling: 'AI is filling', review: 'Ready for your review',
  user: 'You are in control', failed: 'Stopped', closed: 'Closed',
}
const SPECIAL_KEYS = new Set(['Enter', 'Backspace', 'Tab', 'Escape', 'Delete', 'ArrowUp', 'ArrowDown', 'ArrowLeft',
  'ArrowRight', 'Home', 'End', 'PageUp', 'PageDown', ' '])

function message(reason: unknown) {
  return reason instanceof Error ? reason.message : 'Radius could not complete this request. Try again.'
}

function liveUrl(id: string) {
  const base = API || location.origin
  return base.replace(/^http/, 'ws') + `/api/v1/apply-sessions/${encodeURIComponent(id)}/live`
}

function mailtoHref(to: string, subject: string, body: string) {
  const params = new URLSearchParams()
  if (subject) params.set('subject', subject)
  if (body) params.set('body', body)
  const query = params.toString()
  return `mailto:${encodeURIComponent(to)}${query ? `?${query}` : ''}`
}

export type ApplyPanelStatus = {
  sessionActive: boolean
  sessionState?: Session['state']
  emailDraftReady: boolean
  emailSent: boolean
  recipient: string
}

export default function ApplySessionPanel({
  profileId,
  jobId,
  connected,
  closed,
  pdfUrls,
  hasPostingUrl = true,
  postingUrl,
  view = 'all',
  onSwitchView,
  onStatusChange,
}: {
  profileId: number
  jobId: number
  connected: boolean
  closed: boolean
  pdfUrls: string[]
  hasPostingUrl?: boolean
  postingUrl?: string | null
  view?: 'all' | 'form' | 'email'
  onSwitchView?: (next: 'form' | 'email') => void
  onStatusChange?: (status: ApplyPanelStatus) => void
}) {
  const [session, setSession] = useState<Session | null>(null)
  const [companyLimit, setCompanyLimit] = useState<CompanyLimit | null>(null)
  const [sessionChecked, setSessionChecked] = useState(false)
  const [log, setLog] = useState<LogEntry[]>([])
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')
  const [pollError, setPollError] = useState('')
  const [wsState, setWsState] = useState<'connecting' | 'open' | 'reconnecting'>('connecting')
  const [wsAttempt, setWsAttempt] = useState(0)
  const [instruction, setInstruction] = useState('')
  const [actualSize, setActualSize] = useState(false)
  const [choosing, setChoosing] = useState(false)
  const [fileError, setFileError] = useState('')
  const [smtpConfigured, setSmtpConfigured] = useState(false)
  const [allowEmailSend, setAllowEmailSend] = useState(false)
  const [emailComposerOpen, setEmailComposerOpen] = useState(false)
  const [emailTo, setEmailTo] = useState('')
  const [emailSubject, setEmailSubject] = useState('')
  const [emailBody, setEmailBody] = useState('')
  const [emailAttachments, setEmailAttachments] = useState<string[]>([])
  const [emailReason, setEmailReason] = useState('')
  const [emailSending, setEmailSending] = useState(false)
  const [emailError, setEmailError] = useState('')
  const [copiedField, setCopiedField] = useState<'' | 'to' | 'subject' | 'body'>('')
  const [directEmailSend, setDirectEmailSend] = useState<EmailSend | null>(null)
  const [handoffOpen, setHandoffOpen] = useState(false)
  const [handoffCopiedKey, setHandoffCopiedKey] = useState('')
  const [handoffUsedKeys, setHandoffUsedKeys] = useState<Record<string, boolean>>({})
  const [downloadedDocs, setDownloadedDocs] = useState<Record<string, boolean>>({})
  const [handoffError, setHandoffError] = useState('')
  const [savedFilledFields, setSavedFilledFields] = useState<HandoffField[]>([])
  const [initialDocs, setInitialDocs] = useState<{
    documents: string[]
    filenames: Record<string, string>
    labels: Record<string, string>
    defaults: { subject: string; body: string }
    suggestion: EmailDraft | null
    profileFields: HandoffField[]
  }>({ documents: [], filenames: {}, labels: {}, defaults: { subject: '', body: '' }, suggestion: null, profileFields: [] })
  const emailDirty = useRef(false)
  const appliedDraftKey = useRef('')
  const autoOpenedCaptcha = useRef(false)
  const picker = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    setFileError('')
    if (session?.file_request) picker.current?.showModal()
  }, [session?.file_request])
  const canvas = useRef<HTMLCanvasElement>(null)
  const instructionInput = useRef<HTMLInputElement>(null)
  const endSessionButton = useRef<HTMLButtonElement>(null)
  const socket = useRef<WebSocket | null>(null)
  const lastSeq = useRef(0)
  const sessionUrl = session ? `${API}/api/v1/apply-sessions/${encodeURIComponent(session.id)}` : ''

  const applyEmailDraft = useCallback((draft: EmailDraft, force = false) => {
    const key = `${draft.source ?? ''}|${draft.to}|${draft.subject}|${draft.body}|${draft.attachments.join(',')}`
    if (!force && (emailDirty.current || appliedDraftKey.current === key)) return
    appliedDraftKey.current = key
    setEmailTo(draft.to)
    setEmailSubject(draft.subject)
    setEmailBody(draft.body)
    setEmailAttachments(draft.attachments)
    setEmailReason(draft.reason ?? '')
    setEmailComposerOpen(true)
  }, [])

  const receive = useCallback((next: Session) => {
    setSession(next)
    if (typeof next.smtp_configured === 'boolean') setSmtpConfigured(next.smtp_configured)
    if (typeof next.allow_email_send === 'boolean') setAllowEmailSend(next.allow_email_send)
    if (next.email_draft) applyEmailDraft(next.email_draft)
    if (next.filled_fields && next.filled_fields.length > 0) {
      setSavedFilledFields(next.filled_fields)
    }
    if (!autoOpenedCaptcha.current && hasCaptchaBlocker([...(next.needs_user ?? []), next.summary, next.message])) {
      autoOpenedCaptcha.current = true
      setHandoffOpen(true)
    }
    const fresh = next.log.filter(entry => entry.seq > lastSeq.current)
    if (fresh.length) {
      lastSeq.current = fresh[fresh.length - 1].seq
      setLog(current => [...current, ...fresh].slice(-300))
    }
  }, [applyEmailDraft])

  useEffect(() => {
    const controller = new AbortController()
    autoOpenedCaptcha.current = false
    setHandoffOpen(false)
    setHandoffCopiedKey('')
    setHandoffUsedKeys({})
    setDownloadedDocs({})
    setHandoffError('')
    setSavedFilledFields([])
    void applicationRequest<CurrentSessionResponse>(
      `${API}/api/v1/profiles/${profileId}/apply-session?job_id=${jobId}`, { signal: controller.signal },
    ).then(result => {
      setCompanyLimit(result.company_limit?.blocked ? result.company_limit : null)
      setSmtpConfigured(Boolean(result.smtp_configured))
      setInitialDocs({
        documents: result.documents ?? [],
        filenames: result.filenames ?? {},
        labels: result.document_labels ?? {},
        defaults: result.email_defaults ?? { subject: '', body: '' },
        suggestion: result.email_suggestion ?? null,
        profileFields: result.profile_fields ?? [],
      })
      if (result.session) {
        lastSeq.current = 0
        setLog([])
        receive(result.session)
      } else if (result.email_suggestion) {
        setEmailTo(result.email_suggestion.to)
        setEmailSubject(result.email_suggestion.subject)
        setEmailBody(result.email_suggestion.body)
        setEmailAttachments(result.email_suggestion.attachments)
        setEmailReason(result.email_suggestion.reason ?? '')
      } else {
        setEmailSubject(result.email_defaults?.subject ?? '')
        setEmailBody(result.email_defaults?.body ?? '')
        setEmailAttachments(result.documents ?? [])
      }
    }).catch(() => {}).finally(() => {
      if (!controller.signal.aborted) setSessionChecked(true)
    })
    return () => controller.abort()
  }, [profileId, jobId, receive])

  const id = session?.id
  const ended = session?.state === 'closed'
  useEffect(() => {
    if (!id || ended) return
    let stopped = false
    const timer = setInterval(() => {
      void applicationRequest<Session>(`${API}/api/v1/apply-sessions/${encodeURIComponent(id)}?after=${lastSeq.current}`)
        .then(next => {
          if (stopped) return
          setPollError('')
          receive(next)
        })
        .catch(reason => {
          if (stopped) return
          if (reason instanceof ApplicationHttpError && (reason.status === 404 || reason.status === 410)) {
            setPollError('')
            setSession(current => current && { ...current, state: 'closed', message: message(reason), agent_running: false })
            return
          }
          setPollError('Connection interrupted — trying to reconnect…')
        })
    }, 1000)
    return () => { stopped = true; clearInterval(timer) }
  }, [id, ended, receive])

  useEffect(() => {
    if (!id || ended) return
    let active = true
    let retryTimer: ReturnType<typeof setTimeout> | undefined
    setWsState(wsAttempt > 0 ? 'reconnecting' : 'connecting')
    const ws = new WebSocket(liveUrl(id))
    ws.binaryType = 'blob'
    socket.current = ws
    let drawing = false
    ws.onopen = () => {
      if (!active) return
      setWsState('open')
    }
    ws.onmessage = event => {
      if (drawing || !(event.data instanceof Blob)) return
      drawing = true
      void createImageBitmap(event.data).then(image => {
        const target = canvas.current
        if (target) {
          if (target.width !== image.width) target.width = image.width
          if (target.height !== image.height) target.height = image.height
          target.getContext('2d')?.drawImage(image, 0, 0)
        }
        image.close()
      }).finally(() => { drawing = false })
    }
    ws.onclose = () => {
      if (!active) return
      setWsState('reconnecting')
      const delay = Math.min(1500 * (wsAttempt + 1), 5000)
      retryTimer = setTimeout(() => { if (active) setWsAttempt(current => current + 1) }, delay)
    }
    ws.onerror = () => { ws.close() }
    return () => { active = false; clearTimeout(retryTimer); ws.close(); socket.current = null }
  }, [id, ended, wsAttempt])

  async function start() {
    setError('')
    setBusy('Preparing your PDFs…')
    try {
      await Promise.allSettled(pdfUrls.map(url => pollDocumentPdf(url, AbortSignal.timeout(120000))))
      setBusy('Opening the application page…')
      lastSeq.current = 0
      setLog([])
      setSavedFilledFields([])
      setHandoffUsedKeys({})
      autoOpenedCaptcha.current = false
      emailDirty.current = false
      appliedDraftKey.current = ''
      receive(await applicationRequest<Session>(`${API}/api/v1/profiles/${profileId}/apply-session`,
        jsonRequest('POST', { job_id: jobId, allow_email_send: allowEmailSend && smtpConfigured })))
    } catch (reason) { setError(message(reason)) }
    finally { setBusy('') }
  }

  async function sendEmail(event: React.FormEvent) {
    event.preventDefault()
    if (emailSending) return
    setEmailError('')
    setEmailSending(true)
    try {
      await Promise.allSettled(pdfUrls.map(url => pollDocumentPdf(url, AbortSignal.timeout(120000))))
      const payload = {
        to: emailTo.trim(),
        subject: emailSubject.trim(),
        body: emailBody.trim(),
        attachments: emailAttachments,
      }
      if (session && !ended) {
        receive(await applicationRequest<Session>(`${sessionUrl}/send-email`, jsonRequest('POST', payload)))
      } else {
        const result = await applicationRequest<{ email_send: EmailSend; session: Session | null }>(
          `${API}/api/v1/profiles/${profileId}/apply-email`,
          jsonRequest('POST', { job_id: jobId, ...payload }),
        )
        setDirectEmailSend(result.email_send)
        if (result.session) receive(result.session)
      }
    } catch (reason) {
      setEmailError(message(reason))
    } finally {
      setEmailSending(false)
    }
  }

  function openEmailComposer() {
    if (!emailSubject && (session?.email_defaults?.subject || initialDocs.defaults.subject)) {
      setEmailSubject(session?.email_defaults?.subject || initialDocs.defaults.subject)
    }
    if (!emailBody && (session?.email_defaults?.body || initialDocs.defaults.body)) {
      setEmailBody(session?.email_defaults?.body || initialDocs.defaults.body)
    }
    if (!emailTo && initialDocs.suggestion?.to) {
      setEmailTo(initialDocs.suggestion.to)
      setEmailReason(initialDocs.suggestion.reason ?? '')
    }
    if (!emailAttachments.length) {
      setEmailAttachments(session && !ended ? session.documents : initialDocs.documents)
    }
    setEmailComposerOpen(true)
  }

  async function action(path: string, body?: unknown) {
    setError('')
    try {
      const options: RequestInit = body === undefined ? { method: path === '' ? 'DELETE' : 'POST' } : jsonRequest('POST', body)
      const result = await applicationRequest<Session | { closed: boolean }>(`${sessionUrl}${path}`, options)
      if ('state' in result) receive(result)
      else setSession(current => current && { ...current, state: 'closed', agent_running: false })
    } catch (reason) { setError(message(reason)) }
  }

  async function chooseFile(document: string, file?: File) {
    if (!session?.file_request || choosing) return
    setChoosing(true)
    setFileError('')
    try {
      receive(await applicationRequest<Session>(
        `${sessionUrl}/files/${session.file_request}/${encodeURIComponent(document)}`,
        { method: 'POST', body: file },
      ))
    } catch (reason) { setFileError(message(reason)) }
    finally { setChoosing(false) }
  }

  function send(event: Record<string, unknown>) {
    if (socket.current?.readyState === WebSocket.OPEN) socket.current.send(JSON.stringify(event))
  }

  function point(event: React.MouseEvent) {
    const target = canvas.current!
    const box = target.getBoundingClientRect()
    const width = session?.viewport.width ?? target.width
    const height = session?.viewport.height ?? target.height
    return { x: (event.clientX - box.left) * width / box.width, y: (event.clientY - box.top) * height / box.height }
  }

  const interactive = Boolean(session && !session.agent_running && !ended && session.state !== 'starting')
  const interactiveRef = useRef(interactive)
  interactiveRef.current = interactive
  const viewport = useRef(session?.viewport)
  viewport.current = session?.viewport
  const hasScreen = Boolean(session && !ended)

  // React registers wheel listeners as passive; scrolling the form must not scroll Radius too.
  useEffect(() => {
    const target = canvas.current
    if (!target) return
    const wheel = (event: WheelEvent) => {
      if (!interactiveRef.current) return
      event.preventDefault()
      const box = target.getBoundingClientRect()
      const size = viewport.current ?? { width: target.width, height: target.height }
      send({ type: 'wheel', dx: event.deltaX, dy: event.deltaY,
        x: (event.clientX - box.left) * size.width / box.width, y: (event.clientY - box.top) * size.height / box.height })
    }
    target.addEventListener('wheel', wheel, { passive: false })
    return () => target.removeEventListener('wheel', wheel)
  }, [hasScreen])
  const question = (entry: LogEntry) => entry.text.split(': ')[0]
  const filled = new Set(log.filter(entry => entry.kind === 'fill').map(question)).size
  const uploaded = Math.min(session?.documents.length ?? 0,
    new Set(log.filter(entry => entry.kind === 'upload').map(entry => entry.text.split(': ').slice(1).join(': '))).size)
  const emailSend = (session && !ended ? session.email_send : null) ?? directEmailSend
  const emailLocked = emailSend?.status === 'sending' || emailSend?.status === 'sent' || emailSend?.status === 'uncertain'
  const availableDocuments = session && !ended ? session.documents : initialDocs.documents
  const availableFilenames = (session && !ended ? session.filenames : initialDocs.filenames) ?? {}
  const availableLabels = (session && !ended ? session.document_labels : initialDocs.labels) ?? {}
  const effectiveFilledFields = (session && !ended && session.filled_fields ? session.filled_fields : savedFilledFields) ?? []
  const effectiveProfileFields = (session && !ended && session.profile_fields?.length ? session.profile_fields : initialDocs.profileFields) ?? []
  const extraProfileFields = remainingProfileFields(effectiveProfileFields, effectiveFilledFields)
  const handoffUrl = safeExternalUrl(session && !ended ? session.page_url : null) ?? safeExternalUrl(postingUrl)
  const captchaDetected = Boolean(
    session && !ended && hasCaptchaBlocker([...(session.needs_user ?? []), session.summary, session.message]),
  )
  const canShowHandoff = Boolean(
    !emailLocked && !companyLimit?.blocked && (handoffUrl || availableDocuments.length > 0 || effectiveFilledFields.length > 0 || effectiveProfileFields.length > 0),
  )
  const handoffSummaryParts: string[] = []
  if (effectiveFilledFields.length > 0) {
    handoffSummaryParts.push(`${effectiveFilledFields.length} ${effectiveFilledFields.length === 1 ? 'answer' : 'answers'}`)
  }
  if (availableDocuments.length > 0) {
    handoffSummaryParts.push(`${availableDocuments.length} ${availableDocuments.length === 1 ? 'PDF' : 'PDFs'}`)
  }
  const showEmailCard = view === 'email'
    || (view === 'all' && Boolean(emailComposerOpen || (session && !ended && (session.email_draft || session.email_send)) || directEmailSend))
  const showFormSection = view === 'all' || view === 'form'

  useEffect(() => {
    if (view === 'email') openEmailComposer()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view, initialDocs.defaults.subject, initialDocs.defaults.body, initialDocs.suggestion?.to, initialDocs.documents.length])

  useEffect(() => {
    onStatusChange?.({
      sessionActive: Boolean(session && !ended),
      sessionState: session && !ended ? session.state : undefined,
      emailDraftReady: Boolean((session && !ended && session.email_draft) || initialDocs.suggestion?.to),
      emailSent: emailSend?.status === 'sent',
      recipient: emailTo.trim() || initialDocs.suggestion?.to || '',
    })
  }, [session, ended, initialDocs.suggestion?.to, emailSend?.status, emailTo, onStatusChange])

  useEffect(() => {
    if (!copiedField) return
    const timer = window.setTimeout(() => setCopiedField(''), 1600)
    return () => window.clearTimeout(timer)
  }, [copiedField])

  useEffect(() => {
    if (!handoffCopiedKey) return
    const timer = window.setTimeout(() => setHandoffCopiedKey(''), 1800)
    return () => window.clearTimeout(timer)
  }, [handoffCopiedKey])

  async function copyHandoffItem(key: string, value: string) {
    setHandoffError('')
    const ok = await copyTextToClipboard(value)
    if (!ok) {
      setHandoffError('Your browser blocked clipboard access.')
      return
    }
    setHandoffCopiedKey(key)
    setHandoffUsedKeys(current => ({ ...current, [key]: true }))
  }

  function handoffDownloadUrl(key: string) {
    if (session && !ended) {
      return `${sessionUrl}/documents/${encodeURIComponent(key)}`
    }
    return `${API}/api/v1/profiles/${profileId}/apply-documents/${encodeURIComponent(key)}?job_id=${jobId}`
  }

  function renderHandoffField(item: HandoffField) {
    const copiedNow = handoffCopiedKey === item.key
    const usedBefore = Boolean(handoffUsedKeys[item.key])
    const longText = isLongAnswer(item.value)
    return <button
      key={item.key}
      type="button"
      className={`apply-handoff-field${longText ? ' is-long' : ''}${copiedNow ? ' is-copied' : ''}${usedBefore ? ' is-used' : ''}`}
      onClick={() => void copyHandoffItem(item.key, item.value)}
    >
      <span className="apply-handoff-field-body">
        <span className="apply-handoff-field-label">{item.label}</span>
        <span className="apply-handoff-field-value">{item.value}</span>
      </span>
      <span className="apply-handoff-field-action" aria-live="polite">
        {copiedNow ? 'Copied ✓' : usedBefore ? '✓ Copy' : 'Copy'}
      </span>
    </button>
  }

  const handoffSheet = canShowHandoff && handoffOpen ? <section
    className={`apply-handoff${captchaDetected ? ' is-highlighted' : ''}`}
    aria-labelledby="apply-handoff-heading"
  >
    <div className="apply-handoff-head">
      <div>
        <h3 id="apply-handoff-heading">
          {captchaDetected ? 'Verification check — finish in your browser' : 'Finish in your browser'}
        </h3>
        <p className="apply-handoff-sub">
          {captchaDetected
            ? 'This site’s verification check works best in your own browser. Open the form, download your PDFs, and tap any answer to copy.'
            : 'Open the employer’s form in a normal tab. Tap any answer to copy, or download your PDFs for upload.'}
        </p>
        <p className="apply-handoff-sub">After you submit the form, select Finish here to mark it as applied in Journey.</p>
      </div>
      <button type="button" className="text-button" onClick={() => setHandoffOpen(false)}>Hide</button>
    </div>

    {handoffUrl && <div className="apply-handoff-open-row">
      <a className="primary-button apply-handoff-open" href={handoffUrl} target="_blank" rel="noopener noreferrer">
        Open application form ↗
      </a>
      <button
        type="button"
        className={`apply-ghost-btn${handoffCopiedKey === '__url__' ? ' is-copied' : ''}`}
        onClick={() => void copyHandoffItem('__url__', handoffUrl)}
      >
        {handoffCopiedKey === '__url__' ? 'Link copied ✓' : 'Copy link'}
      </button>
    </div>}

    {availableDocuments.length > 0 && <div className="apply-handoff-section">
      <div className="apply-handoff-section-head">
        <span>PDFs to upload</span>
        <span className="apply-handoff-hint">Saves to Downloads</span>
      </div>
      <div className="apply-handoff-docs">
        {availableDocuments.map(key => {
          const filename = availableFilenames[key] ?? `${key}.pdf`
          const title = handoffDocumentTitle(key, availableLabels)
          const saved = Boolean(downloadedDocs[key])
          return <a
            key={key}
            className={`apply-handoff-doc${saved ? ' is-saved' : ''}`}
            href={handoffDownloadUrl(key)}
            download={filename}
            onClick={() => setDownloadedDocs(current => ({ ...current, [key]: true }))}
          >
            <span className="apply-handoff-doc-icon" aria-hidden="true">{saved ? '✓' : '↓'}</span>
            <span className="apply-handoff-doc-meta">
              <strong>{title}</strong>
              <span>{filename}</span>
            </span>
            <span className="apply-handoff-doc-tag">{saved ? 'Saved' : 'PDF'}</span>
          </a>
        })}
      </div>
    </div>}

    {effectiveFilledFields.length > 0 && <div className="apply-handoff-section">
      <div className="apply-handoff-section-head">
        <span>Answers filled by AI ({effectiveFilledFields.length})</span>
        <span className="apply-handoff-hint">Tap to copy</span>
      </div>
      <div className="apply-handoff-list">
        {effectiveFilledFields.map(renderHandoffField)}
      </div>
    </div>}

    {extraProfileFields.length > 0 && (effectiveFilledFields.length > 0 ? <details className="apply-handoff-more">
      <summary>Profile &amp; cover letter ({extraProfileFields.length})</summary>
      <div className="apply-handoff-list">
        {extraProfileFields.map(renderHandoffField)}
      </div>
    </details> : <div className="apply-handoff-section">
      <div className="apply-handoff-section-head">
        <span>Your details &amp; cover letter</span>
        <span className="apply-handoff-hint">Tap to copy</span>
      </div>
      <div className="apply-handoff-list">
        {extraProfileFields.map(renderHandoffField)}
      </div>
    </div>)}

    {handoffError && <p className="preparation-error" role="alert">{handoffError}</p>}
  </section> : null

  async function copyEmailField(field: 'to' | 'subject' | 'body', value: string) {
    if (!value.trim()) return
    try {
      await navigator.clipboard.writeText(value.trim())
      setCopiedField(field)
    } catch {
      setEmailError('Your browser blocked the clipboard.')
    }
  }

  function toggleAttachment(key: string) {
    emailDirty.current = true
    setEmailAttachments(current => current.includes(key) ? current.filter(item => item !== key) : [...current, key])
  }

  return <section id="apply-session-card" className="apply-panel" aria-labelledby={showFormSection ? 'apply-session-heading' : 'apply-email-heading'}>
    {showFormSection && <>
      <div className="apply-panel-head">
        <div>
          <h2 id="apply-session-heading">Application form</h2>
          {!session || ended ? <p className="apply-panel-sub">AI opens the employer’s form and fills it for your review. You submit yourself.</p> : null}
        </div>
        {session && !ended && <span className={`apply-session-state state-${session.state}`} role="status">{STATE_LABEL[session.state]}</span>}
      </div>

      {!sessionChecked ? <div className="preparation-actions" aria-busy="true">
        <span className="visually-hidden">Checking for an active form session…</span>
        <SkeletonBlock width={210} height={42} radius={8} />
      </div> : (!session || ended) && <>
        <div className="apply-primary-actions">
          {hasPostingUrl ? <button type="button" className="primary-button" disabled={!connected || closed || Boolean(busy) || Boolean(companyLimit?.blocked) || emailLocked} onClick={() => void start()}>
            {busy || (ended ? 'Start new AI session' : 'Fill application with AI')}
          </button> : <p className="apply-panel-sub">This posting has no web form URL. Use the Email tab to send your application.</p>}
          <div className="apply-secondary-actions">
            {canShowHandoff && <button type="button" className="apply-ghost-btn" aria-expanded={handoffOpen} onClick={() => setHandoffOpen(current => !current)}>
              {handoffOpen ? 'Hide browser handoff' : 'Fill in your browser'}
            </button>}
            {!emailLocked && (onSwitchView ? <button type="button" className="apply-ghost-btn" disabled={closed || Boolean(companyLimit?.blocked)} onClick={() => onSwitchView('email')}>
              {initialDocs.suggestion?.to ? `Email (${initialDocs.suggestion.to})` : 'Send by email'}
            </button> : !showEmailCard && <button type="button" className="apply-ghost-btn" disabled={closed || Boolean(companyLimit?.blocked)} onClick={openEmailComposer}>
              {initialDocs.suggestion?.to ? `Apply by email (${initialDocs.suggestion.to})` : 'Apply by email instead'}
            </button>)}
            {!connected && hasPostingUrl && <a className="settings-inline-link" href="/settings#applications">Connect AI →</a>}
          </div>
          {ended && session?.message && <p className="apply-panel-sub">{session.message}</p>}
        </div>
        {handoffSheet}
        {hasPostingUrl && smtpConfigured && !companyLimit?.blocked && !emailLocked && <label className="apply-email-optin">
          <input type="checkbox" checked={allowEmailSend} disabled={closed || Boolean(busy)} onChange={event => setAllowEmailSend(event.target.checked)} />
          <span>Allow AI to send by email if no form is available</span>
        </label>}
      </>}
      {(!session || ended) && companyLimit?.blocked && <p className="preparation-warning" role="status">{companyLimit.message}</p>}
      {error && <p className="preparation-error" role="alert">{error}</p>}
      {pollError && <p className="preparation-warning" role="status">{pollError}</p>}

      {session && !ended && <>
        <div className="apply-session-progress" aria-live="polite">
          <span><strong>{filled}</strong> filled</span>
          <span><strong>{uploaded}/{session.documents.length}</strong> PDFs</span>
          {session.message && <span className="apply-session-message">{session.message}</span>}
        </div>

        {interactive && session.file_request && <dialog ref={picker} className="apply-file-picker"
          aria-labelledby="apply-file-title" onCancel={event => { event.preventDefault(); void chooseFile('cancel') }}>
          <h3 id="apply-file-title">Attach a PDF to the employer’s form</h3>
          <p>The employer may receive the file as soon as you select it.</p>
          <fieldset disabled={choosing}>
            {session.documents.map(key => <button key={key} type="button" onClick={() => void chooseFile(key)}>
              {session.filenames?.[key] ?? key}
            </button>)}
            <label>From this device (PDF up to 10 MB)
              <input type="file" accept=".pdf,application/pdf" onChange={event => {
                const file = event.target.files?.[0]
                event.target.value = ''
                if (file) void chooseFile('device', file)
              }} />
            </label>
            <button type="button" onClick={() => void chooseFile('cancel')}>Cancel</button>
          </fieldset>
          {choosing && <p role="status">Updating form…</p>}
          {fileError && <p role="alert">{fileError}</p>}
        </dialog>}
        <div className="apply-session-browser">
          <div className="apply-session-address">
            <span title={session.page_url}>{session.page_title || session.page_url}</span>
            {wsState === 'reconnecting' && <span className="finish-help" role="status">Reconnecting…</span>}
            {handoffUrl && <a className="apply-address-link" href={handoffUrl} target="_blank" rel="noopener noreferrer">
              Open ↗
            </a>}
            <button type="button" aria-pressed={actualSize} onClick={() => setActualSize(current => !current)}>
              {actualSize ? 'Fit' : '1:1'}
            </button>
          </div>
          <div className={`apply-session-screen${interactive ? ' is-interactive' : ''}${actualSize ? ' is-actual-size' : ''}`}>
            <canvas ref={canvas} width={session.viewport.width} height={session.viewport.height} tabIndex={interactive ? 0 : -1}
              aria-label="Live view of the employer's application form"
              aria-describedby={interactive ? 'apply-session-canvas-help' : undefined}
              onClick={event => { if (interactive) { canvas.current?.focus(); send({ type: 'click', ...point(event) }) } }}
              onDoubleClick={event => { if (interactive) send({ type: 'click', double: true, ...point(event) }) }}
              onKeyDown={event => {
                if (!interactive) return
                if (event.shiftKey && event.key === 'Escape') {
                  event.preventDefault()
                  ;(instructionInput.current ?? endSessionButton.current)?.focus()
                  return
                }
                const modifier = event.ctrlKey || event.metaKey || event.altKey
                if (modifier && event.key.length === 1) {
                  if (event.key.toLowerCase() === 'v') return
                  event.preventDefault()
                  send({ type: 'key', key: `${event.ctrlKey || event.metaKey ? 'Control+' : ''}${event.altKey ? 'Alt+' : ''}${event.key}` })
                } else if (SPECIAL_KEYS.has(event.key)) {
                  event.preventDefault()
                  send(event.key === ' ' ? { type: 'text', text: ' ' } : { type: 'key', key: event.shiftKey && event.key === 'Tab' ? 'Shift+Tab' : event.key })
                } else if (event.key.length === 1) {
                  event.preventDefault()
                  send({ type: 'text', text: event.key })
                }
              }}
              onPaste={event => { if (interactive) send({ type: 'text', text: event.clipboardData.getData('text') }) }} />
            {session.agent_running && <div className="apply-session-overlay">
              <span>AI is filling…</span>
              <button type="button" onClick={() => void action('/takeover')}>Take over</button>
            </div>}
          </div>
          {interactive && <p id="apply-session-canvas-help" className="finish-help">Tap the form to type or click. Shift+Esc leaves the form view.</p>}
        </div>

        {session.state === 'review' && <div className="apply-session-review">
          <h3>{emailSend?.status === 'sent' ? 'Application email sent' : session.email_draft ? 'No web form — email draft ready' : session.needs_user.length ? 'A few fields need you' : 'Ready for your review'}</h3>
          {session.summary && <p>{session.summary}</p>}
          {!!session.needs_user.length && <ul>{session.needs_user.map(item => <li key={item}>{item}</li>)}</ul>}
          {session.email_draft && onSwitchView && emailSend?.status !== 'sent' && <button type="button" className="primary-button" onClick={() => onSwitchView('email')}>Review & send email →</button>}
          {emailSend?.status !== 'sent' && !session.email_draft && <p className="finish-help">Check the fields above, then press the employer’s submit button yourself.</p>}
        </div>}

        {canShowHandoff && (handoffOpen ? handoffSheet : <div className="apply-handoff-bar">
          <div className="apply-handoff-bar-text">
            <strong>Finish in your browser</strong>
            <span>{handoffSummaryParts.length ? `${handoffSummaryParts.join(' · ')} ready to copy & upload` : 'Open form, copy details & download PDFs'}</span>
          </div>
          <button type="button" className="apply-ghost-btn" aria-expanded={false} onClick={() => setHandoffOpen(true)}>
            Open handoff
          </button>
        </div>)}

        <div className="apply-session-controls">
          {!session.agent_running && session.state !== 'starting' && <>
            <input ref={instructionInput} className="apply-session-instruction" value={instruction} maxLength={1000}
              placeholder="Note for AI, e.g. “I logged in, continue”"
              onChange={event => setInstruction(event.target.value)} />
            <button type="button" className="apply-ghost-btn" disabled={emailLocked} onClick={() => { void action('/resume', { instruction, allow_email_send: smtpConfigured ? allowEmailSend : false }); setInstruction('') }}>Continue with AI</button>
            {onSwitchView && !emailLocked && <button type="button" className="apply-ghost-btn" onClick={() => onSwitchView('email')}>Email</button>}
          </>}
          <button ref={endSessionButton} type="button" className="apply-ghost-btn is-danger" onClick={() => { if (window.confirm('Close the browser session? Unsent form data is lost.')) void action('') }}>
            End session
          </button>
        </div>
        {!session.agent_running && session.state !== 'starting' && smtpConfigured && !emailLocked && <label className="apply-email-optin">
          <input type="checkbox" checked={allowEmailSend} onChange={event => setAllowEmailSend(event.target.checked)} />
          <span>Allow AI to send by email if no form is available</span>
        </label>}

        <details className="apply-session-log">
          <summary>Activity ({log.length})</summary>
          <ol>{[...log].reverse().map(entry => <li key={entry.seq} className={`log-${entry.kind}`}>
            <span>{entry.kind}</span>{entry.text}
          </li>)}</ol>
        </details>
      </>}
    </>}

    {showEmailCard && <div className={view === 'email' ? 'apply-email-panel' : 'apply-email-card'} aria-labelledby="apply-email-heading">
      <div className="apply-email-head">
        <div>
          <h2 id="apply-email-heading">Send by email</h2>
          {emailReason && <p className="apply-panel-sub">{emailReason}</p>}
        </div>
        {view === 'all' && !emailLocked && !(session && !ended && session.email_draft) && <button type="button" className="text-button" onClick={() => setEmailComposerOpen(false)}>Hide</button>}
      </div>

      {companyLimit?.blocked && <p className="preparation-warning" role="status">{companyLimit.message}</p>}

      {emailSend?.status === 'sent' ? <div className="apply-email-status is-sent" role="status">
        <p><strong>{emailSend.message}</strong>{emailSend.sent_by === 'agent' ? ' (sent by AI)' : ''}</p>
        <p className="finish-help">
          Journey updated to Waiting for reply.{emailSend.sent_copy_folder ? ` Copy saved to ${emailSend.sent_copy_folder}.` : ''}
        </p>
      </div> : emailSend?.status === 'uncertain' ? <div className="apply-email-status is-uncertain" role="alert">
        <p><strong>Delivery outcome uncertain</strong></p>
        <p>{emailSend.message}</p>
      </div> : <form className="apply-email-form" onSubmit={event => void sendEmail(event)}>
        <label>
          <span>To</span>
          <input type="email" required value={emailTo} maxLength={254} placeholder="bewerbung@company.de"
            disabled={emailSending || Boolean(companyLimit?.blocked)}
            onChange={event => { emailDirty.current = true; setEmailTo(event.target.value) }} />
        </label>
        <label>
          <span>Subject</span>
          <input type="text" required value={emailSubject} maxLength={200}
            disabled={emailSending || Boolean(companyLimit?.blocked)}
            onChange={event => { emailDirty.current = true; setEmailSubject(event.target.value) }} />
        </label>
        <label>
          <span>Message</span>
          <textarea required rows={7} value={emailBody} maxLength={20000}
            disabled={emailSending || Boolean(companyLimit?.blocked)}
            onChange={event => { emailDirty.current = true; setEmailBody(event.target.value) }} />
        </label>
        {availableDocuments.length > 0 && <fieldset className="apply-email-attachments" disabled={emailSending}>
          <legend>Attachments</legend>
          {availableDocuments.map(key => <label key={key} className="apply-attachment-row">
            <input type="checkbox" checked={emailAttachments.includes(key)} onChange={() => toggleAttachment(key)} />
            <span>{availableFilenames[key] ?? key}{availableLabels[key] ? ` — ${availableLabels[key]}` : ''}</span>
          </label>)}
        </fieldset>}
        {emailError && <p className="preparation-error" role="alert">{emailError}</p>}
        {emailSend?.status === 'failed' && !emailError && <p className="preparation-error" role="alert">{emailSend.message}</p>}
        <div className="apply-email-actions">
          {smtpConfigured ? <button type="submit" className="primary-button"
            disabled={emailSending || closed || Boolean(companyLimit?.blocked) || !emailTo.trim() || !emailSubject.trim() || !emailBody.trim()}>
            {emailSending ? 'Sending…' : 'Send application email'}
          </button> : <>
            {emailTo.trim() && <a className="primary-button" href={mailtoHref(emailTo.trim(), emailSubject.trim(), emailBody.trim())}>
              Open in email app ↗
            </a>}
            <div className="apply-copy-row">
              <span className="apply-copy-label">Copy</span>
              {emailTo.trim() && <button type="button" className={copiedField === 'to' ? 'is-copied' : ''} onClick={() => void copyEmailField('to', emailTo)}>{copiedField === 'to' ? 'Copied ✓' : 'Email'}</button>}
              {emailSubject.trim() && <button type="button" className={copiedField === 'subject' ? 'is-copied' : ''} onClick={() => void copyEmailField('subject', emailSubject)}>{copiedField === 'subject' ? 'Copied ✓' : 'Subject'}</button>}
              {emailBody.trim() && <button type="button" className={copiedField === 'body' ? 'is-copied' : ''} onClick={() => void copyEmailField('body', emailBody)}>{copiedField === 'body' ? 'Copied ✓' : 'Message'}</button>}
            </div>
            <p className="finish-help">Set SMTP in server config to send directly from Radius.</p>
          </>}
        </div>
      </form>}
    </div>}
  </section>
}
