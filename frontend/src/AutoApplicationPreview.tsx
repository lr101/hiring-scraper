import { useCallback, useEffect, useState } from 'react'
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
  kind: 'cv' | 'letter'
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
  uploaded_documents: string[]
  confirmation: string | null
  actions: AutoApplicationLogEntry[]
}

export type AutoApplicationDetail = AutoApplicationSummary & {
  profile_id: number
  planned_score: number | null
  sending_started_at: string | null
  receipt_recorded: boolean
  language: string | null
  email: AutoApplicationEmailPreview | null
  form_audit?: AutoApplicationFormAudit | null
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
  if (detail.state === 'uncertain') {
    return {
      tone: 'warn',
      heading: 'Submission status needs your verification',
      description: detail.reason || 'Transmission stopped after starting. Check your sent mail or employer portal before retrying.',
    }
  }
  if (detail.state === 'failed') {
    return {
      tone: 'error',
      heading: 'Automatic application failed',
      description: detail.reason || 'Radius stopped retrying this application.',
    }
  }
  if (detail.state === 'needs_manual') {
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
}: {
  ledgerId: number
  compactHeader?: boolean
}) {
  const [detail, setDetail] = useState<AutoApplicationDetail | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [previewKind, setPreviewKind] = useState<'cv' | 'letter' | null>(null)
  const [reloadKey, setReloadKey] = useState(0)

  const reload = useCallback(() => {
    setReloadKey(prev => prev + 1)
  }, [])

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
  const verifiedPdfCount = docs.filter(doc => doc.pdf_available && doc.pdf_verified).length
  const availablePdfCount = docs.filter(doc => doc.pdf_available).length
  const activePdf = previewKind ? docs.find(doc => doc.kind === previewKind && doc.pdf_url) ?? null : null
  const logEntries = detail.log ?? []
  const logDefaultOpen = detail.state === 'uncertain' || detail.state === 'failed'
  const languageLabel = detail.language === 'de' ? 'German' : detail.language === 'en' ? 'English' : null

  return (
    <div className="auto-apply-preview">
      <div className={`auto-apply-verify auto-apply-verify-${summary.tone}`}>
        <div className="auto-apply-verify-copy">
          <strong>{summary.heading}</strong>
          <p>{summary.description}</p>
        </div>
        <div className="auto-apply-verify-badges">
          {detail.receipt_recorded && (
            <span className="auto-apply-verify-pill auto-apply-verify-pill-ok">Receipt saved</span>
          )}
          {docs.length > 0 && (
            <span
              className={`auto-apply-verify-pill ${
                verifiedPdfCount === 2
                  ? 'auto-apply-verify-pill-ok'
                  : availablePdfCount > 0
                    ? 'auto-apply-verify-pill-warn'
                    : 'auto-apply-verify-pill-muted'
              }`}
            >
              {verifiedPdfCount === 2
                ? '2/2 verified PDFs'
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

      {detail.channel === 'email' && detail.email && (
        <div className="auto-apply-email-card" aria-label="Sent email preview">
          <dl className="auto-apply-email-headers">
            <div>
              <dt>To</dt>
              <dd><code>{detail.email.to}</code></dd>
            </div>
            <div>
              <dt>Subject</dt>
              <dd><strong>{detail.email.subject || 'Unavailable'}</strong></dd>
            </div>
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
            {detail.form_audit?.uploaded_documents && detail.form_audit.uploaded_documents.length > 0 && (
              <div>
                <dt>Uploaded</dt>
                <dd>{detail.form_audit.uploaded_documents.join(', ')}</dd>
              </div>
            )}
            {detail.form_audit?.confirmation && (
              <div>
                <dt>Confirmation</dt>
                <dd>{detail.form_audit.confirmation}</dd>
              </div>
            )}
          </dl>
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

      {docs.length > 0 && (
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
