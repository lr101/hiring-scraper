import { useCallback, useEffect, useState } from 'react'
import { buildAutoApplyJobHref } from './autoApply/workspaceModel'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

export type EmailKind = 'acknowledgement' | 'rejection' | 'interview' | 'bounce' | 'other'
type EmailState = 'info' | 'suggested' | 'applied' | 'undone' | 'dismissed'
type InboxView = 'suggestions' | 'all'
type InboxAction = 'confirm' | 'dismiss' | 'undo'

export type InboxStatusData = {
  configured: boolean
  enabled: boolean
  folder: string | null
  last_poll_at: string | null
  last_attempt_at: string | null
  last_error: string | null
  counts: { suggestions: number; total: number }
}

type InboxEmailItem = {
  id: number
  from_address: string
  subject: string
  received_at: string
  snippet: string
  kind: EmailKind
  state: EmailState
  applied_by: 'auto' | 'user' | null
  job_id: number | null
  job_title: string | null
  company_name: string | null
  auto_application_id: number | null
  previous_stage: string | null
}

const KIND_LABELS: Record<EmailKind, string> = {
  acknowledgement: 'Acknowledgement',
  rejection: 'Rejection',
  interview: 'Interview',
  bounce: 'Bounce',
  other: 'Other',
}

const SUGGESTION_TEXT: Partial<Record<EmailKind, string>> = {
  rejection: 'Looks like a rejection. Move the application to Rejected?',
  interview: 'Looks like an interview invitation. Move the application to Interview?',
  bounce: 'The application email bounced. Mark it as needing another way to apply?',
}

function formatDate(iso: string): string {
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

function appliedText(item: InboxEmailItem): string {
  const who = item.applied_by === 'auto' ? 'Applied automatically' : 'Applied'
  if (item.kind === 'bounce') return `${who}: marked as bounced.`
  return `${who}: moved to ${item.kind === 'rejection' ? 'Rejected' : 'Interview'}.`
}

type Props = {
  inboxStatus?: InboxStatusData
  onChanged: () => Promise<void> | void
  standalone?: boolean
  onOpenSettings?: () => void
}

export default function AutoApplyInbox({ inboxStatus, onChanged, standalone = false, onOpenSettings }: Props) {
  const [view, setView] = useState<InboxView>('suggestions')
  const [items, setItems] = useState<InboxEmailItem[]>([])
  const [loading, setLoading] = useState(false)
  const [busyId, setBusyId] = useState<number | null>(null)
  const [errorMsg, setErrorMsg] = useState('')
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    fetch(`${API}/api/v1/auto-apply/inbox?view=${view}`, { cache: 'no-store', signal: controller.signal })
      .then(response => {
        if (!response.ok) throw new Error()
        return response.json() as Promise<{ items: InboxEmailItem[] }>
      })
      .then(data => setItems(data.items ?? []))
      .catch(() => {
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [view, reloadKey])

  const reload = useCallback(() => setReloadKey(key => key + 1), [])

  async function act(emailId: number, action: InboxAction) {
    setBusyId(emailId)
    setErrorMsg('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/inbox/${emailId}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action }),
      })
      if (!response.ok) {
        const data = await response.json().catch(() => null)
        setErrorMsg(typeof data?.detail === 'string' ? data.detail : 'Could not update this email.')
      }
      reload()
      await onChanged()
    } finally {
      setBusyId(null)
    }
  }

  if (!inboxStatus?.enabled) {
    if (!standalone) return null
    return (
      <div className="auto-apply-empty-panel">
        <h3>Employer replies inbox is off</h3>
        <p className="settings-note">
          {inboxStatus?.configured
            ? 'IMAP is configured on the server. Turn on “Read employer replies” in Configuration to poll your inbox every 5 minutes for acknowledgements, interviews, rejections and bounces.'
            : 'Configure read-only IMAP access (RADIUS_APPLY_IMAP_HOST) and enable “Read employer replies” in Configuration to track employer replies automatically.'}
        </p>
        {onOpenSettings && (
          <div>
            <button type="button" className="auto-apply-secondary-btn" onClick={onOpenSettings}>
              Open configuration
            </button>
          </div>
        )}
      </div>
    )
  }
  const counts = inboxStatus.counts

  return (
    <div className={`auto-apply-activity${standalone ? ' auto-apply-inbox-standalone' : ' auto-apply-inbox'}`}>
      <div className="auto-apply-activity-head">
        <h3>Application inbox</h3>
        <button
          type="button"
          className="text-button"
          disabled={loading}
          onClick={() => { reload(); void onChanged() }}
        >
          {loading ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>

      <div className="auto-apply-filters" role="tablist" aria-label="Filter application inbox">
        {([['suggestions', `Suggestions (${counts.suggestions})`], ['all', `All (${counts.total})`]] as const).map(
          ([value, label]) => (
            <button
              key={value}
              type="button"
              role="tab"
              aria-selected={view === value}
              className={view === value ? 'active' : ''}
              onClick={() => setView(value)}
            >
              {label}
            </button>
          ),
        )}
      </div>

      {errorMsg && <p className="settings-error" role="alert">{errorMsg}</p>}

      {items.length === 0 ? (
        <p className="settings-note auto-apply-empty">No employer emails in this view.</p>
      ) : (
        <ul className="auto-apply-list">
          {items.map(item => {
            const busy = busyId === item.id
            return (
              <li key={item.id} className="auto-apply-item auto-apply-inbox-item">
                <div className="auto-apply-item-main">
                  <div className="auto-apply-item-title">
                    <strong>{item.subject || '(No subject)'}</strong>
                    <span className="auto-apply-company">{item.from_address}</span>
                  </div>
                  <div className="auto-apply-item-meta">
                    <span className={`auto-apply-chip auto-apply-inbox-chip-${item.kind}`}>{KIND_LABELS[item.kind]}</span>
                    {item.job_id !== null ? (
                      <a className="auto-apply-inbox-link" href={buildAutoApplyJobHref(item.job_id, '#inbox')}>
                        {[item.job_title || `Job #${item.job_id}`, item.company_name].filter(Boolean).join(' · ')}
                      </a>
                    ) : (
                      <span className="auto-apply-tag">{item.auto_application_id !== null ? 'Auto-apply entry' : 'Unmatched'}</span>
                    )}
                    <span className="auto-apply-time">{formatDate(item.received_at)}</span>
                  </div>
                  {item.snippet && <p className="auto-apply-reason auto-apply-inbox-snippet">{item.snippet}</p>}
                  {item.state === 'suggested' && SUGGESTION_TEXT[item.kind] && (
                    <p className="settings-note">{SUGGESTION_TEXT[item.kind]}</p>
                  )}
                  {item.state === 'applied' && <p className="settings-note">{appliedText(item)}</p>}
                </div>

                <div className="auto-apply-inbox-controls">
                  {item.state === 'suggested' && (
                    <>
                      <button type="button" disabled={busy} onClick={() => void act(item.id, 'confirm')}>
                        Confirm
                      </button>
                      <button
                        type="button"
                        className="auto-apply-secondary-btn"
                        disabled={busy}
                        onClick={() => void act(item.id, 'dismiss')}
                      >
                        Dismiss
                      </button>
                    </>
                  )}
                  {item.state === 'applied' && (
                    <button
                      type="button"
                      className="auto-apply-secondary-btn"
                      disabled={busy}
                      onClick={() => void act(item.id, 'undo')}
                    >
                      Not right? Undo
                    </button>
                  )}
                </div>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}
