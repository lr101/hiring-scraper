import { useState } from 'react'
import { invalidateCache } from './apiCache'
import { emailKindLabel, relativeDate } from './journeyModel'
import type { JourneyEmail } from './journeyModel'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type InboxAction = 'confirm' | 'dismiss' | 'undo'

const SUGGESTION_COPY: Partial<Record<JourneyEmail['kind'], string>> = {
  rejection: 'Looks like a rejection. Move to Rejected?',
  interview: 'Looks like an interview invitation. Move to Interview?',
  bounce: 'Application email bounced. Mark as needing another way to apply?',
}

function appliedCopy(email: JourneyEmail): string {
  const who = email.applied_by === 'auto' ? 'Applied automatically' : 'Applied'
  if (email.kind === 'bounce') return `${who} · marked as bounced`
  return `${who} · moved to ${email.kind === 'rejection' ? 'Rejected' : 'Interview'}`
}

export default function JourneyEmails({
  emails,
  loading = false,
  emptyText = 'No emails matched to this job yet.',
  onChanged,
}: {
  emails: JourneyEmail[] | undefined
  loading?: boolean
  emptyText?: string
  onChanged?: () => Promise<void> | void
}) {
  const [busyId, setBusyId] = useState<number | null>(null)
  const [errorMsg, setErrorMsg] = useState('')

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
        return
      }
      invalidateCache(key => key.startsWith(`${API}/api/v1/applications?`))
      await onChanged?.()
    } catch {
      setErrorMsg('Could not update this email.')
    } finally {
      setBusyId(null)
    }
  }

  if (!emails?.length) return <p className="journey-emails-empty">{loading ? 'Loading emails…' : emptyText}</p>
  return <div className="journey-emails-wrap">
    {errorMsg && <p className="journey-emails-error" role="alert">{errorMsg}</p>}
    <ul className="journey-emails">
      {emails.map(email => {
        const busy = busyId === email.id
        const suggestionText = email.state === 'suggested' ? SUGGESTION_COPY[email.kind] : undefined
        const showControls = Boolean(onChanged)
        return <li key={email.id} className={`journey-email kind-${email.kind} state-${email.state}`}>
          <details>
            <summary>
              <span className="journey-email-kind">{emailKindLabel[email.kind]}</span>
              <span className="journey-email-subject">{email.subject || '(no subject)'}</span>
              <span className="journey-email-from">{email.from_address}</span>
              <time dateTime={email.received_at} title={new Date(email.received_at).toLocaleString()}>
                {relativeDate(email.received_at)}
              </time>
            </summary>
            <p className="journey-email-snippet">{email.snippet || 'No preview text was stored for this email.'}</p>
          </details>
          {suggestionText && (
            <div className="journey-email-status is-suggested">
              <span>{suggestionText}</span>
              {showControls && <span className="journey-email-actions">
                <button type="button" className="journey-email-btn is-primary" disabled={busy}
                  onClick={() => void act(email.id, 'confirm')}>Confirm</button>
                <button type="button" className="journey-email-btn" disabled={busy}
                  onClick={() => void act(email.id, 'dismiss')}>Dismiss</button>
              </span>}
            </div>
          )}
          {email.state === 'applied' && (
            <div className="journey-email-status is-applied">
              <span>{appliedCopy(email)}</span>
              {showControls && <span className="journey-email-actions">
                <button type="button" className="journey-email-btn" disabled={busy}
                  onClick={() => void act(email.id, 'undo')}>Undo</button>
              </span>}
            </div>
          )}
          {(email.state === 'undone' || email.state === 'dismissed') && (
            <div className="journey-email-status is-muted">
              <span>{email.state === 'undone' ? 'Stage change undone' : 'Suggestion dismissed'}</span>
            </div>
          )}
        </li>
      })}
    </ul>
  </div>
}
