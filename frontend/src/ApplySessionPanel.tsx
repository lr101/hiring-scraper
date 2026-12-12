import { useCallback, useEffect, useRef, useState } from 'react'
import { ApplicationHttpError, applicationRequest, jsonRequest, pollDocumentPdf } from './applicationDocuments'
import { SkeletonBlock } from './Skeleton'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type LogEntry = { seq: number; kind: 'system' | 'agent' | 'fill' | 'click' | 'upload' | 'guard'; text: string; at: number }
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
  viewport: { width: number; height: number }
  log: LogEntry[]
}

const STATE_LABEL: Record<Session['state'], string> = {
  starting: 'Opening', ready: 'Ready', filling: 'Codex is filling', review: 'Ready for your review',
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

/** Codex fills the employer's form in a Radius browser; the applicant watches, reviews and submits. */
export default function ApplySessionPanel({ profileId, jobId, connected, closed, pdfUrls }: {
  profileId: number; jobId: number; connected: boolean; closed: boolean; pdfUrls: string[]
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

  const receive = useCallback((next: Session) => {
    setSession(next)
    // Action responses carry the full log; polls carry only new entries. Keep each entry once.
    const fresh = next.log.filter(entry => entry.seq > lastSeq.current)
    if (fresh.length) {
      lastSeq.current = fresh[fresh.length - 1].seq
      setLog(current => [...current, ...fresh].slice(-300))
    }
  }, [])

  // Reattach to a session that is still running (e.g. after a reload).
  useEffect(() => {
    const controller = new AbortController()
    void applicationRequest<{ session: Session | null; company_limit?: CompanyLimit | null }>(
      `${API}/api/v1/profiles/${profileId}/apply-session?job_id=${jobId}`, { signal: controller.signal },
    ).then(result => {
      setCompanyLimit(result.company_limit?.blocked ? result.company_limit : null)
      if (result.session) {
        lastSeq.current = 0
        setLog([])
        receive(result.session)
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
      // Rendered PDFs are cached server-side; this makes sure Codex can attach them.
      await Promise.allSettled(pdfUrls.map(url => pollDocumentPdf(url, AbortSignal.timeout(120000))))
      setBusy('Opening the application page…')
      lastSeq.current = 0
      setLog([])
      receive(await applicationRequest<Session>(`${API}/api/v1/profiles/${profileId}/apply-session`,
        jsonRequest('POST', { job_id: jobId })))
    } catch (reason) { setError(message(reason)) }
    finally { setBusy('') }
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
  // Count each question once, however often it was refilled or verified.
  const question = (entry: LogEntry) => entry.text.split(': ')[0]
  const filled = new Set(log.filter(entry => entry.kind === 'fill').map(question)).size
  const uploaded = Math.min(session?.documents.length ?? 0,
    new Set(log.filter(entry => entry.kind === 'upload').map(entry => entry.text.split(': ').slice(1).join(': '))).size)

  return <section id="apply-session-card" className="application-finish-card apply-session" aria-labelledby="apply-session-heading">
    <div className="apply-session-head">
      <div>
        <h2 id="apply-session-heading">Fill the application form</h2>
        <p className="finish-help">Codex opens the employer's form here and fills it from your profile and documents.
          You watch, review and submit it yourself. Radius never submits for you.</p>
      </div>
      {session && !ended && <span className={`apply-session-state state-${session.state}`} role="status">{STATE_LABEL[session.state]}</span>}
    </div>

    {!sessionChecked ? <div className="preparation-actions" aria-busy="true">
      <span className="visually-hidden">Checking for an active form session…</span>
      <SkeletonBlock width={210} height={42} radius={8} />
    </div> : (!session || ended) && <div className="preparation-actions">
      <button type="button" className="primary-button" disabled={!connected || closed || Boolean(busy) || Boolean(companyLimit?.blocked)} onClick={() => void start()}>
        {busy || (ended ? 'Start a new session' : 'Fill application with Codex')}
      </button>
      {!connected && <a className="settings-inline-link" href="/settings#applications">Connect ChatGPT in Settings →</a>}
      {ended && session?.message && <span className="finish-help">{session.message}</span>}
    </div>}
    {(!session || ended) && companyLimit?.blocked && <p className="preparation-warning" role="status">{companyLimit.message}</p>}
    {error && <p className="preparation-error" role="alert">{error}</p>}
    {pollError && <p className="preparation-warning" role="status">{pollError}</p>}

    {session && !ended && <>
      <div className="apply-session-progress" aria-live="polite">
        <span><strong>{filled}</strong> answers filled</span>
        <span><strong>{uploaded}</strong> of {session.documents.length} documents attached</span>
        <span className="apply-session-message">{session.message}</span>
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
          {wsState === 'reconnecting' && <span className="finish-help" role="status">Reconnecting live view…</span>}
          <button type="button" aria-pressed={actualSize} onClick={() => setActualSize(current => !current)}>
            {actualSize ? 'Fit to width' : 'Actual size'}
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
                if (event.key.toLowerCase() === 'v') return // paste arrives as text below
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
            <span>Codex is filling in the form…</span>
            <button type="button" onClick={() => void action('/takeover')}>Take over</button>
          </div>}
        </div>
        {interactive && <p id="apply-session-canvas-help" className="finish-help">Click into the form to edit it. Type, scroll and paste work as usual. Press Shift+Esc to move focus past the form view.</p>}
      </div>

      {session.state === 'review' && <div className="apply-session-review">
        <h3>{session.needs_user.length ? 'Almost there. A few things need you' : 'Ready for your review'}</h3>
        {session.summary && <p>{session.summary}</p>}
        {!!session.needs_user.length && <ul>{session.needs_user.map(item => <li key={item}>{item}</li>)}</ul>}
        <p className="finish-help">Check every field in the form above, then press the employer's submit button yourself.</p>
      </div>}

      <div className="preparation-actions">
        {!session.agent_running && session.state !== 'starting' && <>
          <input ref={instructionInput} className="apply-session-instruction" value={instruction} maxLength={1000}
            placeholder="Optional note for Codex, e.g. “I logged in, continue”"
            onChange={event => setInstruction(event.target.value)} />
          <button type="button" onClick={() => { void action('/resume', { instruction }); setInstruction('') }}>Let Codex continue</button>
        </>}
        <button ref={endSessionButton} type="button" onClick={() => { if (window.confirm('Close the browser session? Unsent form data is lost.')) void action('') }}>
          End session
        </button>
      </div>

      <details className="apply-session-log">
        <summary>Activity ({log.length})</summary>
        <ol>{[...log].reverse().map(entry => <li key={entry.seq} className={`log-${entry.kind}`}>
          <span>{entry.kind}</span>{entry.text}
        </li>)}</ol>
      </details>
    </>}
  </section>
}
