import { useCallback, useEffect, useState } from 'react'
import type { AutoApplicationDetail, AutoApplicationDocumentInfo } from '../AutoApplicationPreview'
import { SkeletonLine } from '../Skeleton'
import type { InspectorDocTab } from './QueueRow'
import {
  buildAutoApplyEditDocsHref,
  buildAutoApplyJobHref,
  buildWorkspaceHash,
  getItemIssue,
  totalPdfIssues,
  type AutoApplicationItem,
  type WorkspaceLane,
  userSkippable,
} from './workspaceModel'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type ExtendedDetail = Omit<AutoApplicationDetail, 'documents'> & {
  evidence?: {
    final_url: string | null
    confirmation_attempt: string | null
    stopped_without_finish: boolean
  }
  stopped_without_finish?: boolean
  documents: AutoApplicationDocumentInfo[]
}

type Props = {
  item: AutoApplicationItem
  lane: WorkspaceLane
  position: { current: number; total: number } | null
  activeDocTab: InspectorDocTab
  onSelectDocTab: (tab: InspectorDocTab) => void
  approveArmed: boolean
  busyAction: string | null
  hasPrev: boolean
  hasNext: boolean
  onPrev: () => void
  onNext: () => void
  onCloseMobile: () => void
  onApprove: (item: AutoApplicationItem) => void
  onSkip: (item: AutoApplicationItem) => void
  onMarkSent: (item: AutoApplicationItem) => void
  onConfirmNotSent: (item: AutoApplicationItem) => void
  onRecheck: (item: AutoApplicationItem) => void
  onRerender: (item: AutoApplicationItem) => void
  onRegenerate: (item: AutoApplicationItem) => void
  regenerateDisabledReason?: string
}

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

function formatBytes(bytes: number | null | undefined): string | null {
  if (bytes == null || bytes < 0) return null
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${Math.round(bytes / 1024)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

function isHttpUrl(value: string | null | undefined): boolean {
  return typeof value === 'string' && /^https?:\/\//i.test(value.trim())
}

export default function Inspector({
  item,
  lane,
  position,
  activeDocTab,
  onSelectDocTab,
  approveArmed,
  busyAction,
  hasPrev,
  hasNext,
  onPrev,
  onNext,
  onCloseMobile,
  onApprove,
  onSkip,
  onMarkSent,
  onConfirmNotSent,
  onRecheck,
  onRerender,
  onRegenerate,
  regenerateDisabledReason,
}: Props) {
  const [detail, setDetail] = useState<ExtendedDetail | null>(null)
  const [loadingDetail, setLoadingDetail] = useState(true)
  const [detailError, setDetailError] = useState('')
  const [confirmNotSent, setConfirmNotSent] = useState(false)
  const [showRawDetail, setShowRawDetail] = useState(false)
  const [reloadTick, setReloadTick] = useState(0)

  const reloadDetail = useCallback(() => setReloadTick(prev => prev + 1), [])

  useEffect(() => {
    setConfirmNotSent(false)
    setShowRawDetail(false)
    setDetail(null)
    setDetailError('')
    setLoadingDetail(true)
    const controller = new AbortController()
    fetch(`${API}/api/v1/auto-apply/applications/${item.id}`, {
      cache: 'no-store',
      signal: controller.signal,
    })
      .then(async response => {
        const data = await response.json().catch(() => null)
        if (!response.ok) {
          throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not load details.')
        }
        return data as ExtendedDetail
      })
      .then(data => {
        if (!controller.signal.aborted) {
          setDetail(data)
        }
      })
      .catch(err => {
        if (!controller.signal.aborted) {
          setDetailError(err instanceof Error ? err.message : 'Could not load details.')
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingDetail(false)
      })
    return () => controller.abort()
  }, [item.id, reloadTick])

  const issue = getItemIssue(item)
  const pdfIssues = totalPdfIssues(item)
  const applyUrl = item.apply_url || (isHttpUrl(item.target) ? item.target.trim() : null)
  const portalUrl = detail?.evidence?.final_url && isHttpUrl(detail.evidence.final_url)
    ? detail.evidence.final_url
    : applyUrl

  const cvSummary = item.documents_summary?.cv ?? null
  const letterSummary = item.documents_summary?.letter ?? null
  const cvDetail = detail?.documents?.find(d => d.kind === 'cv') ?? null
  const letterDetail = detail?.documents?.find(d => d.kind === 'letter') ?? null

  const cvPdfUrl = cvDetail?.pdf_url || cvSummary?.pdf_url || null
  const letterPdfUrl = letterDetail?.pdf_url || letterSummary?.pdf_url || null
  const cvDownloadUrl = cvDetail?.download_url || cvSummary?.download_url || null
  const letterDownloadUrl = letterDetail?.download_url || letterSummary?.download_url || null
  const cvFilename = cvDetail?.filename || cvSummary?.filename || 'CV.pdf'
  const letterFilename = letterDetail?.filename || letterSummary?.filename || 'Cover letter.pdf'
  const cvPages = cvDetail?.pages ?? cvSummary?.pages ?? null
  const letterPages = letterDetail?.pages ?? letterSummary?.pages ?? null
  const cvIssueCount = cvDetail?.pdf_issues ?? cvSummary?.pdf_issues ?? 0
  const letterIssueCount = letterDetail?.pdf_issues ?? letterSummary?.pdf_issues ?? 0

  const hasEmailTab = item.channel === 'email'
  const hasAnyPdf = Boolean(cvPdfUrl || letterPdfUrl)
  const effectiveTab: InspectorDocTab =
    activeDocTab === 'email' && hasEmailTab
      ? 'email'
      : activeDocTab === 'letter' && letterPdfUrl
        ? 'letter'
        : activeDocTab === 'cv' && cvPdfUrl
          ? 'cv'
          : letterPdfUrl && letterIssueCount > 0
            ? 'letter'
            : hasEmailTab && item.state === 'awaiting_approval'
              ? 'email'
              : cvPdfUrl
                ? 'cv'
                : letterPdfUrl
                  ? 'letter'
                  : hasEmailTab
                    ? 'email'
                    : 'cv'

  const activePdfUrl = effectiveTab === 'cv' ? cvPdfUrl : effectiveTab === 'letter' ? letterPdfUrl : null
  const activeDownloadUrl = effectiveTab === 'cv' ? cvDownloadUrl : effectiveTab === 'letter' ? letterDownloadUrl : null
  const activeFilename = effectiveTab === 'cv' ? cvFilename : letterFilename
  const activeDocDetail = effectiveTab === 'cv' ? cvDetail : effectiveTab === 'letter' ? letterDetail : null
  const activePdfIssueDetails = activeDocDetail?.pdf_issue_details ?? []

  const langLabel = item.language === 'de' ? 'German' : item.language === 'en' ? 'English' : null
  const returnHash = buildWorkspaceHash('queue', lane, item.id)
  const jobHref =
    item.job_id != null
      ? buildAutoApplyJobHref(item.job_id, returnHash, detail?.profile_id)
      : null
  const editDocsHref =
    item.job_id != null
      ? buildAutoApplyEditDocsHref(item.job_id, returnHash, detail?.profile_id)
      : null

  const approveLabel =
    busyAction === 'approve'
      ? 'Approving…'
      : approveArmed
        ? 'Press a again to send'
        : pdfIssues > 0 || (item.reason || '').startsWith('Review before approving:')
          ? `Approve despite ${Math.max(1, pdfIssues)} issue${Math.max(1, pdfIssues) === 1 ? '' : 's'}`
          : 'Approve & send'

  return (
    <article className="aa-inspector" aria-label={`Application inspector for ${item.job_title || `record ${item.id}`}`}>
      <div className="aa-inspector-mobile-nav">
        <button type="button" className="aa-ghost-btn aa-mobile-back-btn" onClick={onCloseMobile}>
          ← Back to queue
        </button>
        <div className="aa-mobile-pager">
          {position && position.total > 1 && (
            <span className="aa-mobile-position" aria-label={`Application ${position.current} of ${position.total}`}>
              {position.current} / {position.total}
            </span>
          )}
          <button type="button" className="aa-ghost-btn aa-mobile-step-btn" disabled={!hasPrev} onClick={onPrev} aria-label="Previous application">
            ‹
          </button>
          <button type="button" className="aa-ghost-btn aa-mobile-step-btn" disabled={!hasNext} onClick={onNext} aria-label="Next application">
            ›
          </button>
        </div>
      </div>

      <header className="aa-inspector-head">
        <div className="aa-inspector-title-row">
          <h2 className="aa-inspector-title">
            {jobHref ? (
              <a href={jobHref}>{item.job_title || `Job #${item.job_id}`}</a>
            ) : (
              item.job_title || 'Job no longer available'
            )}
          </h2>
          {item.planned_score != null && (
            <span className="aa-score-pill aa-score-pill-lg">Score {item.planned_score}/100</span>
          )}
        </div>
        <div className="aa-inspector-sub">
          {item.company_name && <strong>{item.company_name}</strong>}
          <span className="aa-dot">·</span>
          <span>{item.channel === 'email' ? 'Email' : 'Website'}</span>
          {langLabel && (
            <>
              <span className="aa-dot">·</span>
              <span>{langLabel}</span>
            </>
          )}
          <span className="aa-dot">·</span>
          <span>{item.mode === 'live' ? 'Live' : 'Dry run'}</span>
          {editDocsHref && (
            <>
              <span className="aa-dot">·</span>
              <a className="aa-inline-link" href={editDocsHref}>
                Edit documents
              </a>
            </>
          )}
        </div>
        <div className="aa-inspector-target">
          {item.channel === 'email' ? (
            <span>To: <code>{item.target}</code></span>
          ) : applyUrl ? (
            <a href={applyUrl} target="_blank" rel="noopener noreferrer" className="aa-target-url">
              {applyUrl} ↗
            </a>
          ) : (
            <span>{item.target || 'No apply URL'}</span>
          )}
        </div>
      </header>

      <section className={`aa-callout aa-callout-${issue.tone}`} aria-label="Status and next step">
        <div className="aa-callout-copy">
          <strong>{issue.title}</strong>
          {issue.action && <p>{issue.action}</p>}
          {item.state === 'uncertain' && detail?.evidence?.final_url && (
            <p className="aa-callout-evidence">
              Last page:{' '}
              <a href={detail.evidence.final_url} target="_blank" rel="noopener noreferrer">
                {detail.evidence.final_url} ↗
              </a>
            </p>
          )}
          {issue.detail && (
            <div className="aa-callout-detail-wrap">
              <button
                type="button"
                className="text-button aa-detail-toggle"
                aria-expanded={showRawDetail}
                onClick={() => setShowRawDetail(prev => !prev)}
              >
                {showRawDetail ? 'Hide technical details' : 'Technical details'}
              </button>
              {showRawDetail && <p className="aa-callout-raw">{issue.detail}</p>}
            </div>
          )}
        </div>
      </section>

      <div className="aa-action-bar" role="toolbar" aria-label="Application actions">
        {item.state === 'awaiting_approval' && (
          <>
            {item.can_regenerate && (
              <button
                type="button"
                className="aa-btn-primary"
                disabled={busyAction !== null || Boolean(regenerateDisabledReason)}
                title={regenerateDisabledReason || 'Regenerate CV and cover letter with your updated profile.'}
                onClick={() => onRegenerate(item)}
              >
                {busyAction === 'regenerate' ? 'Queuing…' : 'Regenerate documents'}
              </button>
            )}
            <button
              type="button"
              className={`${item.can_regenerate ? 'aa-btn-secondary' : 'aa-btn-primary'}${approveArmed ? ' is-armed' : ''}`}
              disabled={busyAction !== null || Boolean(item.stale_inputs)}
              title={item.stale_inputs ? 'Regenerate documents after profile changes before approving.' : undefined}
              onClick={() => onApprove(item)}
            >
              {approveLabel}
            </button>
            {item.can_rerender && (
              <button
                type="button"
                className="aa-btn-secondary"
                disabled={busyAction !== null}
                onClick={() => onRerender(item)}
              >
                {busyAction === 'rerender' ? 'Re-rendering…' : 'Re-render PDFs'}
              </button>
            )}
            <button
              type="button"
              className="aa-btn-secondary"
              disabled={busyAction !== null}
              title="Skip this role here and mark it Not interested in your Journey."
              onClick={() => onSkip(item)}
            >
              Not interested
            </button>
          </>
        )}

        {item.state === 'uncertain' && (
          <>
            <button
              type="button"
              className="aa-btn-primary"
              disabled={busyAction !== null}
              onClick={() => onMarkSent(item)}
            >
              It went out
            </button>
            {confirmNotSent ? (
              <>
                <button
                  type="button"
                  className="aa-btn-danger"
                  disabled={busyAction !== null}
                  onClick={() => onConfirmNotSent(item)}
                >
                  Confirm: didn&apos;t go out
                </button>
                <button
                  type="button"
                  className="aa-ghost-btn"
                  disabled={busyAction !== null}
                  onClick={() => setConfirmNotSent(false)}
                >
                  Cancel
                </button>
              </>
            ) : (
              <button
                type="button"
                className="aa-btn-secondary"
                disabled={busyAction !== null}
                onClick={() => setConfirmNotSent(true)}
              >
                Didn&apos;t go out — allow again?
              </button>
            )}
            {portalUrl && (
              <a href={portalUrl} target="_blank" rel="noopener noreferrer" className="aa-btn-link">
                Open portal ↗
              </a>
            )}
          </>
        )}

        {item.state === 'needs_manual' && (
          <>
            {applyUrl && (
              <a href={applyUrl} target="_blank" rel="noopener noreferrer" className="aa-btn-primary aa-btn-link-primary">
                Open apply link ↗
              </a>
            )}
            {item.can_regenerate && (
              <button
                type="button"
                className="aa-btn-secondary"
                disabled={busyAction !== null || Boolean(regenerateDisabledReason)}
                title={regenerateDisabledReason || 'Regenerate CV and cover letter with your updated profile.'}
                onClick={() => onRegenerate(item)}
              >
                {busyAction === 'regenerate' ? 'Queuing…' : 'Regenerate documents'}
              </button>
            )}
            {item.can_recheck && (
              <button
                type="button"
                className="aa-btn-secondary"
                disabled={busyAction !== null}
                onClick={() => onRecheck(item)}
              >
                {busyAction === 'recheck' ? 'Re-checking…' : 'Re-check now'}
              </button>
            )}
            {item.can_rerender && (
              <button
                type="button"
                className="aa-btn-secondary"
                disabled={busyAction !== null}
                onClick={() => onRerender(item)}
              >
                {busyAction === 'rerender' ? 'Re-rendering…' : 'Re-render PDFs'}
              </button>
            )}
            <button
              type="button"
              className="aa-btn-secondary"
              disabled={busyAction !== null}
              onClick={() => onMarkSent(item)}
            >
              Mark as sent
            </button>
            {item.send_attempted ? (
              confirmNotSent ? (
                <>
                  <button
                    type="button"
                    className="aa-btn-danger"
                    disabled={busyAction !== null}
                    onClick={() => onConfirmNotSent(item)}
                  >
                    Confirm: didn&apos;t go out
                  </button>
                  <button
                    type="button"
                    className="aa-ghost-btn"
                    onClick={() => setConfirmNotSent(false)}
                  >
                    Cancel
                  </button>
                </>
              ) : (
                <button
                  type="button"
                  className="aa-btn-secondary"
                  disabled={busyAction !== null}
                  onClick={() => setConfirmNotSent(true)}
                >
                  Didn&apos;t go out — allow again?
                </button>
              )
            ) : (
              <button
                type="button"
                className="aa-btn-secondary"
                disabled={busyAction !== null}
                title="Skip this role here and mark it Not interested in your Journey."
                onClick={() => onSkip(item)}
              >
                Not interested
              </button>
            )}
            {cvDownloadUrl && (
              <a href={`${API}${cvDownloadUrl}`} download={cvFilename} className="aa-btn-link">
                ↓ CV
              </a>
            )}
            {letterDownloadUrl && (
              <a href={`${API}${letterDownloadUrl}`} download={letterFilename} className="aa-btn-link">
                ↓ Letter
              </a>
            )}
          </>
        )}

        {item.state !== 'awaiting_approval' && item.state !== 'uncertain' && item.state !== 'needs_manual' && (
          <>
            {item.can_regenerate && (
              <button
                type="button"
                className="aa-btn-primary"
                disabled={busyAction !== null || Boolean(regenerateDisabledReason)}
                title={regenerateDisabledReason || 'Regenerate CV and cover letter with your updated profile.'}
                onClick={() => onRegenerate(item)}
              >
                {busyAction === 'regenerate' ? 'Queuing…' : 'Regenerate documents'}
              </button>
            )}
            {userSkippable(item) && (
              <button
                type="button"
                className="aa-btn-secondary"
                disabled={busyAction !== null}
                title="Skip this role here and mark it Not interested in your Journey."
                onClick={() => onSkip(item)}
              >
                Not interested
              </button>
            )}
            {applyUrl && (
              <a href={applyUrl} target="_blank" rel="noopener noreferrer" className="aa-btn-link">
                Open posting ↗
              </a>
            )}
            {cvDownloadUrl && (
              <a href={`${API}${cvDownloadUrl}`} download={cvFilename} className="aa-btn-link">
                ↓ CV
              </a>
            )}
            {letterDownloadUrl && (
              <a href={`${API}${letterDownloadUrl}`} download={letterFilename} className="aa-btn-link">
                ↓ Letter
              </a>
            )}
          </>
        )}
      </div>

      {(hasAnyPdf || hasEmailTab) ? (
        <section className="aa-doc-stage" aria-label="Document and email preview">
          <div className="aa-doc-bar">
            <div className="aa-doc-tabs" role="tablist" aria-label="Preview document">
              <button
                type="button"
                role="tab"
                aria-selected={effectiveTab === 'cv'}
                disabled={!cvPdfUrl}
                className={effectiveTab === 'cv' ? 'active' : ''}
                onClick={() => onSelectDocTab('cv')}
              >
                CV
                {cvPages != null && <span className="aa-doc-meta">{cvPages}p</span>}
                {cvIssueCount > 0 && <span className="aa-doc-warn">⚠</span>}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={effectiveTab === 'letter'}
                disabled={!letterPdfUrl}
                className={effectiveTab === 'letter' ? 'active' : ''}
                onClick={() => onSelectDocTab('letter')}
              >
                Cover letter
                {letterPages != null && <span className="aa-doc-meta">{letterPages}p</span>}
                {letterIssueCount > 0 && <span className="aa-doc-warn">⚠</span>}
              </button>
              {hasEmailTab && (
                <button
                  type="button"
                  role="tab"
                  aria-selected={effectiveTab === 'email'}
                  className={effectiveTab === 'email' ? 'active' : ''}
                  onClick={() => onSelectDocTab('email')}
                >
                  Email
                </button>
              )}
            </div>

            {activePdfUrl && (
              <div className="aa-doc-links">
                {activeDocDetail?.size_bytes != null && (
                  <span className="aa-doc-size">{formatBytes(activeDocDetail.size_bytes)}</span>
                )}
                <a
                  href={`${API}${activePdfUrl}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="aa-inline-link"
                >
                  Open PDF ↗
                </a>
                {activeDownloadUrl && (
                  <a
                    href={`${API}${activeDownloadUrl}`}
                    download={activeFilename}
                    className="aa-inline-link"
                  >
                    Download
                  </a>
                )}
              </div>
            )}
          </div>

          {activePdfIssueDetails.length > 0 && effectiveTab !== 'email' && (
            <div className="aa-pdf-issue-strip" role="status">
              {activePdfIssueDetails.map((msg, idx) => (
                <span key={idx}>{msg}</span>
              ))}
            </div>
          )}

          {effectiveTab === 'email' ? (
            <div className="aa-email-stage">
              {loadingDetail ? (
                <div className="aa-email-loading">
                  <SkeletonLine width={240} height={14} />
                  <SkeletonLine width={320} height={14} />
                </div>
              ) : detail?.email ? (
                <>
                  <dl className="auto-apply-email-headers">
                    <div>
                      <dt>To</dt>
                      <dd><code>{detail.email.to}</code></dd>
                    </div>
                    <div>
                      <dt>Subject</dt>
                      <dd><strong>{detail.email.subject || 'Unavailable'}</strong></dd>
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
                    <p className="auto-apply-preview-note">Email text is unavailable.</p>
                  )}
                </>
              ) : (
                <p className="auto-apply-preview-note">Email preview unavailable.</p>
              )}
            </div>
          ) : activePdfUrl ? (
            <iframe
              key={`${item.id}-${effectiveTab}-${activePdfUrl}`}
              className="aa-pdf-frame"
              title={`PDF preview: ${activeFilename}`}
              src={`${API}${activePdfUrl}#view=FitH`}
            />
          ) : (
            <div className="aa-no-pdf">
              <p>No PDF has been prepared for this application yet.</p>
              {editDocsHref && (
                <a href={editDocsHref} className="aa-inline-link">
                  Prepare documents on job page →
                </a>
              )}
            </div>
          )}
        </section>
      ) : (
        <section className="aa-no-pdf-card">
          <p>
            <strong>No PDFs prepared yet.</strong>{' '}
            {item.blocker === 'channel'
              ? 'This job was held before document preparation because its application route was unclear.'
              : item.blocker === 'base_cv'
                ? 'Confirm a base CV in the posting language under Profile, then re-check.'
                : 'Documents will be prepared once this role is eligible or opened on the job page.'}
          </p>
          {editDocsHref && (
            <a href={editDocsHref} className="aa-inline-link">
              Open document studio for this job →
            </a>
          )}
        </section>
      )}

      {detailError && (
        <p className="settings-error" role="alert">
          {detailError}{' '}
          <button type="button" className="text-button" onClick={reloadDetail}>Retry</button>
        </p>
      )}

      {detail?.replies && detail.replies.length > 0 && (
        <section className="aa-secondary-box">
          <h3>Matched inbox replies ({detail.replies.length})</h3>
          <ul className="auto-apply-reply-list">
            {detail.replies.map(reply => (
              <li key={reply.id} className="auto-apply-reply-item">
                <div className="auto-apply-item-meta">
                  <span className={`auto-apply-chip auto-apply-inbox-chip-${reply.kind}`}>{reply.kind}</span>
                  {reply.from_address && <strong>{reply.from_address}</strong>}
                  {reply.received_at && <span className="auto-apply-time">{formatDateTime(reply.received_at)}</span>}
                </div>
                {reply.subject && <p className="auto-apply-reply-subject">{reply.subject}</p>}
                {reply.snippet && <p className="auto-apply-reason">{reply.snippet}</p>}
              </li>
            ))}
          </ul>
        </section>
      )}

      {detail?.form_audit?.actions && detail.form_audit.actions.length > 0 && (
        <details
          className="aa-details-box"
          open={item.state === 'uncertain' || item.blocker === 'website' || item.blocker === 'captcha'}
        >
          <summary>Form answers &amp; portal activity ({detail.form_audit.actions.length})</summary>
          {detail.form_audit.uploaded_documents.length > 0 && (
            <p className="aa-audit-meta">
              Uploaded: <strong>{detail.form_audit.uploaded_documents.join(', ')}</strong>
            </p>
          )}
          <ul className="auto-apply-log-list">
            {detail.form_audit.actions.map((entry, idx) => (
              <li key={`${entry.at}-${idx}`}>
                <span className="auto-apply-log-kind">{entry.kind}</span>
                <span>{entry.text}</span>
              </li>
            ))}
          </ul>
        </details>
      )}

      {detail?.log && detail.log.length > 0 && (
        <details className="aa-details-box" open={item.state === 'failed'}>
          <summary>Delivery log ({detail.log.length})</summary>
          <ol className="auto-apply-log-list">
            {detail.log.map((entry, idx) => (
              <li key={`${entry.at}-${idx}`}>
                <time dateTime={entry.at}>{formatDateTime(entry.at)}</time>
                <span>{entry.text}</span>
              </li>
            ))}
          </ol>
        </details>
      )}
    </article>
  )
}
