import { useCallback, useEffect, useState } from 'react'
import { invalidateCache } from './apiCache'
import {
  extractAddressedTo,
  extractCompletenessWarnings,
  extractEmailAttachments,
  extractFilledFields,
  extractUploadedDocuments,
  handoffDocumentTitle,
} from './applyHandoff'
import { SkeletonBlock, SkeletonLine } from './Skeleton'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

export type AutoApplicationSummary = {
  id: number
  job_id: number | null
  job_title: string | null
  company_name: string | null
  channel: 'email' | 'form'
  target: string
  mode: 'dry_run' | 'live'
  state:
    | 'queued'
    | 'preparing'
    | 'awaiting_approval'
    | 'ready'
    | 'sending'
    | 'sent'
    | 'dry_run_done'
    | 'needs_manual'
    | 'failed'
    | 'skipped'
    | 'uncertain'
  send_attempted: boolean
  reason: string | null
  attempts: number
  next_attempt_at: string | null
  message_id?: string | null
  has_documents?: boolean
  log?: AutoApplicationLogEntry[]
  created_at: string
  updated_at: string
  sent_at: string | null
  notified_at: string | null
  notification_status: 'sent' | 'skipped' | 'pending' | 'not_configured' | 'failed' | null
}

export type AutoApplicationLogEntry = {
  at: string
  kind: string
  text: string
}

export type AutoApplicationDocumentInfo = {
  kind: string
  label: string
  filename: string
  version: number | null
  template: string | null
  available: boolean
  pdf_available: boolean
  pdf_verified: boolean
  pdf_issues?: number
  pdf_issue_details?: string[]
  pages: number | null
  size_bytes: number | null
  pdf_url: string | null
  download_url: string | null
}

export type AutoApplicationEmailPreview = {
  to: string
  subject: string | null
  body: string | null
  message_id: string | null
  source: 'snapshot' | 'reconstructed' | 'fallback' | 'unavailable'
  attachments?: Record<string, string> | string[] | null
  contact_name?: string | null
  salutation?: string | null
  completeness_warnings?: unknown
  missing_asks?: unknown
}

export type AutoApplicationReply = {
  id: number
  from_address: string | null
  subject: string | null
  received_at: string | null
  snippet: string | null
  kind: string
  state: string
}

export type AutoApplicationFormAudit = {
  uploaded_documents?: string[]
  filled_fields?: unknown
  completeness_warnings?: unknown
  missing_asks?: unknown
  confirmation: string | null
  actions: AutoApplicationLogEntry[]
}

export type AutoApplicationIssue = {
  title: string
  action: string
  tone: 'ok' | 'info' | 'warn' | 'error' | 'muted'
  detail: string | null
}

export type AutoApplicationDetail = AutoApplicationSummary & {
  profile_id: number
  planned_score: number | null
  sending_started_at: string | null
  receipt_recorded: boolean
  language: string | null
  apply_url?: string | null
  issue?: AutoApplicationIssue | null
  stale_inputs?: boolean
  has_user_edits?: boolean
  can_regenerate?: boolean
  can_rerender?: boolean
  can_recheck?: boolean
  evidence?: {
    final_url: string | null
    confirmation_attempt: string | null
    stopped_without_finish: boolean
  } | null
  email: AutoApplicationEmailPreview | null
  email_snapshot?: {
    to?: string | null
    subject?: string | null
    body?: string | null
    attachments?: Record<string, string> | string[] | null
    contact_name?: string | null
    salutation?: string | null
  } | null
  form_audit?: AutoApplicationFormAudit | null
  filled_fields?: unknown
  uploaded_documents?: unknown
  completeness_warnings?: unknown
  missing_asks?: unknown
  attachments?: Array<{ key?: string; filename?: string } | string> | Record<string, string> | null
  skipped_attachments?: string[] | null
  approval?: { approved_at: string | null; allow_user_origin: boolean } | null
  documents: AutoApplicationDocumentInfo[]
  replies: AutoApplicationReply[]
}

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

function formatBytes(bytes: number | null): string | null {
  if (bytes == null || bytes < 0) return null
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function isHttpUrl(value: string | null | undefined): boolean {
  return typeof value === 'string' && /^https?:\/\//i.test(value.trim())
}

function verificationSummary(detail: AutoApplicationDetail): {
  tone: 'ok' | 'info' | 'warn' | 'error'
  heading: string
  description: string
} {
  const bounced = detail.replies.some(reply => reply.kind === 'bounce')
  if (detail.state === 'sent' && bounced) {
    return {
      tone: 'error',
      heading: 'Bounce detected after sending',
      description: 'An automatic delivery failure was matched in your application inbox. Review the reply below.',
    }
  }
  if (detail.state === 'sent' && detail.channel === 'email') {
    const smtpLogged = (detail.log ?? []).some(entry => entry.text === 'Email sent.')
    return {
      tone: 'ok',
      heading: `Email sent on ${formatDateTime(detail.sent_at)}`,
      description: smtpLogged
        ? 'Your SMTP server accepted this message with the attached PDFs shown below.'
        : 'Marked as sent. Review the email preview and attachments below.',
    }
  }
  if (detail.state === 'sent' && detail.channel === 'form') {
    return {
      tone: 'ok',
      heading: `Website application submitted on ${formatDateTime(detail.sent_at)}`,
      description: 'Submission was confirmed and recorded with a durable send receipt.',
    }
  }
  if (detail.state === 'dry_run_done') {
    return {
      tone: 'info',
      heading: 'Dry run preview — nothing was sent',
      description: 'This is the exact application Radius prepared without contacting the employer.',
    }
  }
  if (detail.state === 'awaiting_approval') {
    if (detail.stale_inputs) {
      return {
        tone: 'warn',
        heading: detail.has_user_edits
          ? 'Profile changed — update hand-edited documents'
          : 'Profile changed — regenerate before approving',
        description: detail.has_user_edits
          ? 'Your profile changed after these documents were prepared. Open Edit documents to update them before approving.'
          : 'Your profile or base CV changed after these documents were prepared. Regenerate documents before approving.',
      }
    }
    if (detail.issue?.title) {
      return {
        tone: detail.issue.tone === 'muted' ? 'info' : detail.issue.tone,
        heading: detail.issue.title,
        description: detail.issue.action || detail.reason || 'Review the prepared application below and approve to send.',
      }
    }
    return {
      tone: 'info',
      heading: 'Waiting for your approval before sending',
      description: detail.reason || 'Review the prepared email and PDFs below, then approve to send.',
    }
  }
  if (detail.state === 'uncertain') {
    return {
      tone: 'warn',
      heading: detail.issue?.title || 'Submission status needs your verification',
      description: detail.issue?.action || detail.reason || 'Transmission stopped after starting. Check your sent mail or employer portal before retrying.',
    }
  }
  if (detail.state === 'failed') {
    return {
      tone: 'error',
      heading: detail.issue?.title || 'Automatic application failed',
      description: detail.issue?.action || detail.reason || 'Radius stopped retrying this application.',
    }
  }
  if (detail.state === 'needs_manual') {
    if (detail.issue?.title) {
      return {
        tone: detail.issue.tone === 'muted' ? 'warn' : detail.issue.tone,
        heading: detail.issue.title,
        description: detail.issue.action || detail.reason || 'This application requires your input.',
      }
    }
    return {
      tone: 'warn',
      heading: detail.reason === 'form_ready' ? 'Ready for you to complete' : 'Paused for manual completion',
      description: detail.reason === 'form_ready'
        ? 'Documents are prepared. Open the employer link to finish applying.'
        : detail.reason || 'This application requires your input.',
    }
  }
  return {
    tone: 'info',
    heading: `Current state: ${detail.state.replaceAll('_', ' ')}`,
    description: detail.reason || 'Preview of the current prepared application details.',
  }
}

export default function AutoApplicationPreview({
  ledgerId,
  compactHeader = false,
  onChanged,
}: {
  ledgerId: number
  compactHeader?: boolean
  onChanged?: () => Promise<void> | void
}) {
  const [detail, setDetail] = useState<AutoApplicationDetail | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [previewKind, setPreviewKind] = useState<string | null>(null)
  const [reloadKey, setReloadKey] = useState(0)
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [actionError, setActionError] = useState('')
  const [actionNotice, setActionNotice] = useState('')
  const [confirmNotSent, setConfirmNotSent] = useState(false)

  const reload = useCallback(() => {
    setReloadKey(prev => prev + 1)
  }, [])

  useEffect(() => {
    setConfirmNotSent(false)
    setActionError('')
    setActionNotice('')
  }, [ledgerId])

  async function runAction(
    key: string,
    path: string,
    { body, notice }: { body?: Record<string, unknown>; notice: string | ((data: { state?: string } | null) => string) },
  ) {
    setBusyAction(key)
    setActionError('')
    setActionNotice('')
    try {
      const response = await fetch(`${API}${path}`, {
        method: 'POST',
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not update this application.')
      }
      setConfirmNotSent(false)
      setActionNotice(typeof notice === 'string' ? notice : notice(data))
      invalidateCache(cacheKey =>
        cacheKey.startsWith(`${API}/api/v1/applications?`)
        || (detail?.job_id != null && cacheKey.startsWith(`${API}/api/v1/jobs/${detail.job_id}`)),
      )
      reload()
      await onChanged?.()
    } catch (reason) {
      setActionError(reason instanceof Error ? reason.message : 'Could not update this application.')
    } finally {
      setBusyAction(null)
    }
  }

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError('')
    fetch(`${API}/api/v1/auto-apply/applications/${ledgerId}`, {
      cache: 'no-store',
      signal: controller.signal,
    })
      .then(async response => {
        const data = await response.json().catch(() => null)
        if (!response.ok) {
          throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not load application preview.')
        }
        return data as AutoApplicationDetail
      })
      .then(data => {
        if (!controller.signal.aborted) {
          setDetail(data)
        }
      })
      .catch(reason => {
        if (!controller.signal.aborted) {
          setError(reason instanceof Error ? reason.message : 'Could not load application preview.')
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [ledgerId, reloadKey])

  if (loading) {
    return (
      <div className="auto-apply-preview auto-apply-preview-loading" aria-busy="true" aria-label="Loading sent application preview">
        <SkeletonLine width={220} height={15} />
        <SkeletonBlock height={110} radius={10} />
        <SkeletonLine width={180} height={13} />
      </div>
    )
  }

  if (error || !detail) {
    return (
      <div className="auto-apply-preview" role="alert">
        <p className="settings-error">
          {error || 'Could not load application preview.'}{' '}
          <button type="button" className="text-button" onClick={reload}>Retry</button>
        </p>
      </div>
    )
  }

  const summary = verificationSummary(detail)
  const docs = detail.documents ?? []
  const snapshotAttachments = extractEmailAttachments(detail)
  const docFilenames = new Set(docs.map(doc => doc.filename.trim().toLowerCase()))
  const docKinds = new Set(docs.map(doc => doc.kind.trim().toLowerCase()))
  const extraAttachments = snapshotAttachments.filter(item => (
    !docFilenames.has(item.filename.toLowerCase()) && !docKinds.has(item.key.toLowerCase())
  ))
  const filledFields = extractFilledFields(detail)
  const uploadedDocuments = extractUploadedDocuments(detail)
  const completenessWarnings = extractCompletenessWarnings(detail)
  const addressedTo = extractAddressedTo(detail)
  const verifiedPdfCount = docs.filter(doc => doc.pdf_available && doc.pdf_verified).length
  const availablePdfCount = docs.filter(doc => doc.pdf_available).length
  const activePdf = previewKind ? docs.find(doc => doc.kind === previewKind && doc.pdf_url) ?? null : null
  const logEntries = detail.log ?? []
  const logDefaultOpen = detail.state === 'uncertain' || detail.state === 'failed'
  const languageLabel = detail.language === 'de' ? 'German' : detail.language === 'en' ? 'English' : null
  const totalPdfIssues = docs.reduce((sum, doc) => sum + (doc.pdf_issues ?? 0), 0)
  const portalUrl = detail.evidence?.final_url && isHttpUrl(detail.evidence.final_url)
    ? detail.evidence.final_url
    : isHttpUrl(detail.apply_url)
      ? detail.apply_url!.trim()
      : isHttpUrl(detail.target)
        ? detail.target.trim()
        : null
  const showManualActions =
    detail.state === 'awaiting_approval'
    || detail.state === 'uncertain'
    || detail.state === 'needs_manual'

  return (
    <div className="auto-apply-preview">
      <div className={`auto-apply-verify auto-apply-verify-${summary.tone}`}>
        <div className="auto-apply-verify-copy">
          <strong>{summary.heading}</strong>
          <p>{summary.description}</p>
          {detail.state === 'uncertain' && detail.evidence?.final_url && (
            <p>
              Last page:{' '}
              <a href={detail.evidence.final_url} target="_blank" rel="noopener noreferrer">
                {detail.evidence.final_url} ↗
              </a>
            </p>
          )}
        </div>
        <div className="auto-apply-verify-badges">
          {detail.receipt_recorded && (
            <span className="auto-apply-verify-pill auto-apply-verify-pill-ok">Receipt saved</span>
          )}
          {docs.length > 0 && (
            <span
              className={`auto-apply-verify-pill ${
                verifiedPdfCount === docs.length
                  ? 'auto-apply-verify-pill-ok'
                  : availablePdfCount > 0
                    ? 'auto-apply-verify-pill-warn'
                    : 'auto-apply-verify-pill-muted'
              }`}
            >
              {verifiedPdfCount === docs.length
                ? `${verifiedPdfCount}/${docs.length} verified PDFs`
                : `${availablePdfCount}/${docs.length} PDFs stored`}
            </span>
          )}
          {detail.planned_score != null && (
            <span className="auto-apply-verify-pill auto-apply-verify-pill-muted">
              Score {detail.planned_score}/100
            </span>
          )}
        </div>
      </div>

      {showManualActions && (
        <div className="auto-apply-preview-actions" role="toolbar" aria-label="Auto-apply actions">
          {detail.state === 'awaiting_approval' && (
            <>
              {detail.can_regenerate && (
                <button
                  type="button"
                  className="auto-apply-primary-btn"
                  disabled={busyAction !== null}
                  onClick={() => void runAction(
                    'regenerate',
                    `/api/v1/auto-apply/applications/${detail.id}/regenerate`,
                    { notice: 'Queued document regeneration from your updated profile.' },
                  )}
                >
                  {busyAction === 'regenerate' ? 'Queuing…' : 'Regenerate documents'}
                </button>
              )}
              <button
                type="button"
                className={detail.can_regenerate ? 'auto-apply-secondary-btn' : 'auto-apply-primary-btn'}
                disabled={busyAction !== null || Boolean(detail.stale_inputs)}
                title={detail.stale_inputs ? 'Regenerate outdated documents before approving.' : undefined}
                onClick={() => void runAction(
                  'approve',
                  `/api/v1/auto-apply/applications/${detail.id}/approve`,
                  {
                    notice: data => data?.state === 'ready'
                      ? 'Approved for sending.'
                      : 'Not sent yet. The application route changed, so Radius is preparing it again.',
                  },
                )}
              >
                {busyAction === 'approve'
                  ? 'Approving…'
                  : totalPdfIssues > 0 || (detail.reason || '').startsWith('Review before approving:')
                    ? `Approve despite ${Math.max(1, totalPdfIssues)} ${Math.max(1, totalPdfIssues) === 1 ? 'issue' : 'issues'}`
                    : 'Approve & send'}
              </button>
              {detail.can_rerender && (
                <button
                  type="button"
                  className="auto-apply-secondary-btn"
                  disabled={busyAction !== null}
                  onClick={() => void runAction(
                    'rerender',
                    `/api/v1/auto-apply/applications/${detail.id}/rerender`,
                    { notice: 'Queued fresh PDF render.' },
                  )}
                >
                  {busyAction === 'rerender' ? 'Re-rendering…' : 'Re-render PDFs'}
                </button>
              )}
              <button
                type="button"
                className="auto-apply-secondary-btn"
                disabled={busyAction !== null}
                onClick={() => void runAction(
                  'skip',
                  `/api/v1/auto-apply/applications/${detail.id}/resolve`,
                  { body: { resolution: 'skipped' }, notice: 'Marked as not interested.' },
                )}
              >
                Not interested
              </button>
            </>
          )}

          {detail.state === 'uncertain' && (
            <>
              <button
                type="button"
                className="auto-apply-primary-btn"
                disabled={busyAction !== null}
                onClick={() => void runAction(
                  'sent',
                  `/api/v1/auto-apply/applications/${detail.id}/resolve`,
                  { body: { resolution: 'sent' }, notice: 'Marked as sent and moved to Applied.' },
                )}
              >
                {busyAction === 'sent' ? 'Saving…' : 'It went out'}
              </button>
              {confirmNotSent ? (
                <>
                  <button
                    type="button"
                    className="auto-apply-danger-btn"
                    disabled={busyAction !== null}
                    onClick={() => void runAction(
                      'not_sent',
                      `/api/v1/auto-apply/applications/${detail.id}/resolve`,
                      {
                        body: { resolution: 'skipped', confirm_not_sent: true },
                        notice: 'Confirmed it did not go out; cleared reservation.',
                      },
                    )}
                  >
                    {busyAction === 'not_sent' ? 'Saving…' : 'Confirm: didn’t go out'}
                  </button>
                  <button
                    type="button"
                    className="auto-apply-secondary-btn"
                    disabled={busyAction !== null}
                    onClick={() => setConfirmNotSent(false)}
                  >
                    Cancel
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  className="auto-apply-secondary-btn"
                  disabled={busyAction !== null}
                  onClick={() => setConfirmNotSent(true)}
                >
                  Didn’t go out — allow again?
                </button>
              )}
              {portalUrl && (
                <a className="auto-apply-link-btn" href={portalUrl} target="_blank" rel="noopener noreferrer">
                  Open portal ↗
                </a>
              )}
            </>
          )}

          {detail.state === 'needs_manual' && (
            <>
              <button
                type="button"
                className="auto-apply-primary-btn"
                disabled={busyAction !== null}
                onClick={() => void runAction(
                  'sent',
                  `/api/v1/auto-apply/applications/${detail.id}/resolve`,
                  { body: { resolution: 'sent' }, notice: 'Marked as sent and moved to Applied.' },
                )}
              >
                {busyAction === 'sent' ? 'Saving…' : 'Mark as sent'}
              </button>
              {detail.can_regenerate && (
                <button
                  type="button"
                  className="auto-apply-secondary-btn"
                  disabled={busyAction !== null}
                  onClick={() => void runAction(
                    'regenerate',
                    `/api/v1/auto-apply/applications/${detail.id}/regenerate`,
                    { notice: 'Queued document regeneration from your updated profile.' },
                  )}
                >
                  {busyAction === 'regenerate' ? 'Queuing…' : 'Regenerate documents'}
                </button>
              )}
              {detail.can_recheck && (
                <button
                  type="button"
                  className="auto-apply-secondary-btn"
                  disabled={busyAction !== null}
                  onClick={() => void runAction(
                    'recheck',
                    `/api/v1/auto-apply/applications/${detail.id}/recheck`,
                    { notice: 'Queued for fresh eligibility & document checks.' },
                  )}
                >
                  {busyAction === 'recheck' ? 'Re-checking…' : 'Re-check now'}
                </button>
              )}
              {detail.can_rerender && (
                <button
                  type="button"
                  className="auto-apply-secondary-btn"
                  disabled={busyAction !== null}
                  onClick={() => void runAction(
                    'rerender',
                    `/api/v1/auto-apply/applications/${detail.id}/rerender`,
                    { notice: 'Queued fresh PDF render.' },
                  )}
                >
                  {busyAction === 'rerender' ? 'Re-rendering…' : 'Re-render PDFs'}
                </button>
              )}
              {detail.send_attempted ? (
                confirmNotSent ? (
                  <>
                    <button
                      type="button"
                      className="auto-apply-danger-btn"
                      disabled={busyAction !== null}
                      onClick={() => void runAction(
                        'not_sent',
                        `/api/v1/auto-apply/applications/${detail.id}/resolve`,
                        {
                          body: { resolution: 'skipped', confirm_not_sent: true },
                          notice: 'Confirmed it did not go out; cleared reservation.',
                        },
                      )}
                    >
                      {busyAction === 'not_sent' ? 'Saving…' : 'Confirm: didn’t go out'}
                    </button>
                    <button
                      type="button"
                      className="auto-apply-secondary-btn"
                      disabled={busyAction !== null}
                      onClick={() => setConfirmNotSent(false)}
                    >
                      Cancel
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    className="auto-apply-secondary-btn"
                    disabled={busyAction !== null}
                    onClick={() => setConfirmNotSent(true)}
                  >
                    Didn’t go out — allow again?
                  </button>
                )
              ) : (
                <button
                  type="button"
                  className="auto-apply-secondary-btn"
                  disabled={busyAction !== null}
                  onClick={() => void runAction(
                    'skip',
                    `/api/v1/auto-apply/applications/${detail.id}/resolve`,
                    { body: { resolution: 'skipped' }, notice: 'Marked as not interested.' },
                  )}
                >
                  Not interested
                </button>
              )}
            </>
          )}
        </div>
      )}

      {actionNotice && <p className="settings-saved" role="status">{actionNotice}</p>}
      {actionError && <p className="settings-error" role="alert">{actionError}</p>}

      {completenessWarnings.length > 0 && (
        <div className="auto-apply-verify auto-apply-verify-warn" role="status" aria-label="Completeness warnings">
          <div className="auto-apply-verify-copy">
            <strong>Check before sending ({completenessWarnings.length})</strong>
            <ul className="auto-apply-log-list">
              {completenessWarnings.map(warning => (
                <li key={warning}>
                  <span>{warning}</span>
                </li>
              ))}
            </ul>
          </div>
        </div>
      )}

      {detail.channel === 'email' && detail.email && (
        <div className="auto-apply-email-card" aria-label="Sent email preview">
          <dl className="auto-apply-email-headers">
            <div>
              <dt>To</dt>
              <dd><code>{detail.email.to}</code></dd>
            </div>
            {addressedTo && (
              <div>
                <dt>Addressed to</dt>
                <dd>{addressedTo}</dd>
              </div>
            )}
            <div>
              <dt>Subject</dt>
              <dd><strong>{detail.email.subject || 'Unavailable'}</strong></dd>
            </div>
            {snapshotAttachments.length > 0 && (
              <div>
                <dt>Attachments</dt>
                <dd>{snapshotAttachments.map(item => item.filename).join(', ')}</dd>
              </div>
            )}
            <div>
              <dt>{detail.sent_at ? 'Sent' : 'Prepared'}</dt>
              <dd>
                {detail.sent_at
                  ? formatDateTime(detail.sent_at)
                  : detail.mode === 'dry_run'
                    ? `Dry run · ${formatDateTime(detail.updated_at)}`
                    : formatDateTime(detail.updated_at)}
                {languageLabel ? ` · ${languageLabel}` : ''}
              </dd>
            </div>
            {detail.email.message_id && (
              <div>
                <dt>Message-ID</dt>
                <dd><code className="auto-apply-msgid">{detail.email.message_id}</code></dd>
              </div>
            )}
          </dl>
          {detail.email.body ? (
            <pre className="auto-apply-email-body">{detail.email.body}</pre>
          ) : (
            <p className="auto-apply-preview-note">
              Email text is unavailable because the job or cover letter version is no longer stored.
            </p>
          )}
          {detail.email.source === 'reconstructed' && (
            <p className="auto-apply-preview-note">
              Reconstructed from the exact cover letter version and profile details used for this application.
            </p>
          )}
          {detail.email.source === 'fallback' && (
            <p className="auto-apply-preview-note">
              Standard email wording shown because the tailored cover letter document is not attached to this record.
            </p>
          )}
        </div>
      )}

      {detail.channel === 'form' && (
        <div className="auto-apply-form-summary">
          <dl className="auto-apply-email-headers">
            <div>
              <dt>Apply link</dt>
              <dd>
                {isHttpUrl(detail.target) ? (
                  <a href={detail.target} target="_blank" rel="noopener noreferrer">{detail.target}</a>
                ) : (
                  <span>{detail.target || '—'}</span>
                )}
              </dd>
            </div>
            {languageLabel && (
              <div>
                <dt>Language</dt>
                <dd>{languageLabel}</dd>
              </div>
            )}
            {detail.state === 'awaiting_approval' && (
              <div>
                <dt>Approval scope</dt>
                <dd>
                  Approving authorizes the prepared PDFs and an automated website attempt; answers to site-specific questions discovered on the employer portal cannot be previewed beforehand.
                </dd>
              </div>
            )}
            {uploadedDocuments.length > 0 && (
              <div>
                <dt>Uploaded</dt>
                <dd>{uploadedDocuments.join(', ')}</dd>
              </div>
            )}
            {detail.form_audit?.confirmation && (
              <div>
                <dt>Confirmation</dt>
                <dd>{detail.form_audit.confirmation}</dd>
              </div>
            )}
          </dl>
          {filledFields.length > 0 && (
            <details className="auto-apply-activity-details" open={filledFields.length <= 6}>
              <summary>Filled form fields ({filledFields.length})</summary>
              <dl className="auto-apply-email-headers">
                {filledFields.map((field, index) => (
                  <div key={`${field.label}-${index}`}>
                    <dt>{field.label}</dt>
                    <dd>{field.value}</dd>
                  </div>
                ))}
              </dl>
            </details>
          )}
          {detail.form_audit?.actions && detail.form_audit.actions.length > 0 && (
            <details className="auto-apply-activity-details">
              <summary>Form answers &amp; actions ({detail.form_audit.actions.length})</summary>
              <ul className="auto-apply-log-list">
                {detail.form_audit.actions.map((entry, idx) => (
                  <li key={`${entry.at}-${idx}`}>
                    <span className="auto-apply-log-kind">{entry.kind}</span>{' '}
                    <span>{entry.text}</span>
                  </li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}

      {(docs.length > 0 || extraAttachments.length > 0) && (
        <div className="auto-apply-attachments">
          <div className="auto-apply-attachments-head">
            <h4>{detail.channel === 'email' ? 'Attached PDFs' : 'Prepared PDFs'}</h4>
            {!compactHeader && detail.job_id && (
              <a
                className="auto-apply-inbox-link"
                href={`/jobs/${detail.job_id}/apply?profile_id=${detail.profile_id}`}
              >
                Open document editor
              </a>
            )}
          </div>
          <ul className="auto-apply-attachment-list">
            {docs.map(doc => {
              const sizeLabel = formatBytes(doc.size_bytes)
              const metaParts = [
                doc.version != null ? `v${doc.version}` : null,
                doc.pages != null ? `${doc.pages} ${doc.pages === 1 ? 'page' : 'pages'}` : null,
                sizeLabel,
              ].filter(Boolean)
              const pdfHref = doc.pdf_url ? `${API}${doc.pdf_url}` : null
              const downloadHref = doc.download_url ? `${API}${doc.download_url}` : null
              const isOpen = previewKind === doc.kind && Boolean(pdfHref)
              return (
                <li key={doc.kind} className="auto-apply-attachment-item">
                  <div className="auto-apply-attachment-info">
                    <div className="auto-apply-attachment-name">
                      <strong>{doc.filename}</strong>
                      {doc.pdf_available ? (
                        <span className={`auto-apply-chip ${doc.pdf_verified ? 'auto-apply-chip-sent' : 'auto-apply-chip-uncertain'}`}>
                          {doc.pdf_verified ? 'Verified PDF' : 'Stored PDF'}
                        </span>
                      ) : (
                        <span className="auto-apply-chip auto-apply-chip-skipped">
                          {doc.version != null ? 'PDF not stored' : 'Not prepared'}
                        </span>
                      )}
                    </div>
                    <span className="auto-apply-attachment-meta">
                      {doc.label}{metaParts.length > 0 ? ` · ${metaParts.join(' · ')}` : ''}
                    </span>
                  </div>
                  {pdfHref && downloadHref && (
                    <div className="auto-apply-attachment-actions">
                      <button
                        type="button"
                        className="auto-apply-secondary-btn"
                        aria-expanded={isOpen}
                        onClick={() => setPreviewKind(prev => (prev === doc.kind ? null : doc.kind))}
                      >
                        {isOpen ? 'Hide PDF' : 'Preview PDF'}
                      </button>
                      <a
                        className="auto-apply-link-btn"
                        href={pdfHref}
                        target="_blank"
                        rel="noopener noreferrer"
                      >
                        Open ↗
                      </a>
                      <a
                        className="auto-apply-link-btn"
                        href={downloadHref}
                        download={doc.filename}
                      >
                        Download
                      </a>
                    </div>
                  )}
                </li>
              )
            })}
            {extraAttachments.map(item => (
              <li key={item.key} className="auto-apply-attachment-item">
                <div className="auto-apply-attachment-info">
                  <div className="auto-apply-attachment-name">
                    <strong>{item.filename}</strong>
                    <span className="auto-apply-chip auto-apply-chip-sent">Attached</span>
                  </div>
                  <span className="auto-apply-attachment-meta">{handoffDocumentTitle(item.key)}</span>
                </div>
              </li>
            ))}
          </ul>
          {activePdf && activePdf.pdf_url && (
            <div className="auto-apply-pdf-viewer">
              <div className="auto-apply-pdf-viewer-bar">
                <span>{activePdf.filename}</span>
                <div className="auto-apply-pdf-viewer-links">
                  <a
                    href={`${API}${activePdf.pdf_url}`}
                    target="_blank"
                    rel="noopener noreferrer"
                  >
                    Open in new tab ↗
                  </a>
                  <button
                    type="button"
                    className="text-button"
                    onClick={() => setPreviewKind(null)}
                  >
                    Close preview
                  </button>
                </div>
              </div>
              <iframe
                className="auto-apply-pdf-frame"
                title={`PDF preview: ${activePdf.filename}`}
                src={`${API}${activePdf.pdf_url}`}
              />
            </div>
          )}
        </div>
      )}

      {detail.replies.length > 0 && (
        <div className="auto-apply-replies">
          <h4>Matched inbox replies ({detail.replies.length})</h4>
          <ul className="auto-apply-reply-list">
            {detail.replies.map(reply => (
              <li key={reply.id} className="auto-apply-reply-item">
                <div className="auto-apply-item-meta">
                  <span className={`auto-apply-chip auto-apply-inbox-chip-${reply.kind}`}>
                    {reply.kind}
                  </span>
                  {reply.from_address && <strong>{reply.from_address}</strong>}
                  {reply.received_at && <span className="auto-apply-time">{formatDateTime(reply.received_at)}</span>}
                </div>
                {reply.subject && <p className="auto-apply-reply-subject">{reply.subject}</p>}
                {reply.snippet && <p className="auto-apply-reason">{reply.snippet}</p>}
              </li>
            ))}
          </ul>
        </div>
      )}

      {logEntries.length > 0 && (
        <details className="auto-apply-log" open={logDefaultOpen}>
          <summary>Delivery log ({logEntries.length} {logEntries.length === 1 ? 'event' : 'events'})</summary>
          <ol className="auto-apply-log-list">
            {logEntries.map((entry, index) => (
              <li key={`${entry.at}-${index}`}>
                <time dateTime={entry.at}>{formatDateTime(entry.at)}</time>
                <span>{entry.text}</span>
              </li>
            ))}
          </ol>
        </details>
      )}
    </div>
  )
}
