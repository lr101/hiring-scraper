import { useCallback, useEffect, useRef, useState } from 'react'
import { LatestRequest, loadClampedPage } from './inboxPaging'
import { InboxViewTracker, disagreeingKindChoices } from './inboxReview'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

export type EmailKind =
  | 'acknowledgement'
  | 'rejection'
  | 'interview'
  | 'offer'
  | 'request'
  | 'bounce'
  | 'delivery_delay'
  | 'unparseable'
  | 'too_large'
  | 'size_unknown'
  | 'other'

export type UserEmailKind =
  | 'acknowledgement'
  | 'rejection'
  | 'interview'
  | 'offer'
  | 'request'
  | 'bounce'
  | 'delivery_delay'
  | 'other'

export type InboxFilter = 'needs_review' | 'action_needed' | 'unmatched' | 'all'

export type InboxStatusData = {
  configured: boolean
  enabled?: boolean
  folder: string
  last_poll_at: string | null
  last_attempt_at: string | null
  last_error: string | null
  counts: {
    total: number
    needs_review: number
    unmatched: number
    action_needed: number
  }
}

export type EffectPreview = {
  action: 'stage_change' | 'sheet_suggestion' | 'ledger_bounce' | 'flag' | 'none'
  text: string
}

export type InboxEmailItem = {
  id: number
  uid: number | null
  message_id: string
  from_address: string
  from_domain: string
  subject: string
  received_at: string
  snippet: string
  kind: EmailKind
  label: string
  confidence: number
  match_strength?: 'strong' | 'weak' | 'user' | 'none'
  needs_review_reason?: string | null
  auto_application_id: number | null
  job_id: number | null
  external_application_id: number | null
  applied: boolean
  previous_stage: string | null
  can_undo: boolean
  ignored: boolean
  resolved_by: 'auto' | 'user'
  needs_review: boolean
  action_needed: boolean
  suggested_status: string | null
  application_label: string | null
  application_stage: string | null
  model_status?: 'pending' | 'confirmed' | 'disagreed' | 'unavailable' | null
  model_kind?: string | null
  model_confidence?: number | null
  evidence_quote?: string | null
  model_quote_invalid?: boolean
  effect_preview?: EffectPreview | null
  created_at: string
}

type AssignableTarget = {
  key: string
  label: string
  auto_application_id: number | null
  job_id: number | null
  external_application_id: number | null
}

type PendingConfirmation = {
  emailId: number
  summary: string
  body: Record<string, unknown>
}

const KIND_OPTIONS: { value: UserEmailKind; label: string }[] = [
  { value: 'interview', label: 'Interview' },
  { value: 'offer', label: 'Offer' },
  { value: 'request', label: 'Action needed (request)' },
  { value: 'rejection', label: 'Rejection' },
  { value: 'acknowledgement', label: 'Received (ack)' },
  { value: 'bounce', label: 'Bounced' },
  { value: 'delivery_delay', label: 'Delivery delay' },
  { value: 'other', label: 'Other' },
]

const EFFECT_CONFIRM_KINDS = new Set<string>(['interview', 'rejection', 'bounce', 'offer', 'request'])

// Same threshold as the server (AUTO_EFFECT_MIN_CONFIDENCE).
const MIN_CONFIDENCE = 0.8

const KIND_LABELS: Record<string, string> = {
  acknowledgement: 'Received',
  rejection: 'Rejection',
  interview: 'Interview',
  offer: 'Offer',
  request: 'Action needed',
  other: 'Other',
}

function formatDate(iso: string | null): string {
  if (!iso) return 'Never'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

function targetKeyForEmail(item: InboxEmailItem): string {
  if (item.auto_application_id !== null) return `auto:${item.auto_application_id}`
  if (item.external_application_id !== null && item.job_id === null) return `ext:${item.external_application_id}`
  if (item.job_id !== null) return `job:${item.job_id}`
  return ''
}

function singleTargetPayload(target: AssignableTarget): Record<string, number> | null {
  if (target.key.startsWith('auto:') && target.auto_application_id !== null) {
    return { auto_application_id: target.auto_application_id }
  }
  if (target.key.startsWith('job:') && target.job_id !== null) {
    return { job_id: target.job_id }
  }
  if (target.key.startsWith('ext:') && target.external_application_id !== null) {
    return { external_application_id: target.external_application_id }
  }
  if (target.auto_application_id !== null) return { auto_application_id: target.auto_application_id }
  if (target.job_id !== null) return { job_id: target.job_id }
  if (target.external_application_id !== null) return { external_application_id: target.external_application_id }
  return null
}

function requiresConfirmation(item: InboxEmailItem, targetKind: string, hasTarget: boolean): boolean {
  if (!hasTarget || !EFFECT_CONFIRM_KINDS.has(targetKind)) return false
  return (
    item.confidence < MIN_CONFIDENCE ||
    item.match_strength === 'weak' ||
    Boolean(item.needs_review_reason)
  )
}

function formatReviewReason(item: InboxEmailItem): string | null {
  if (item.needs_review_reason === 'duplicate_message_id') return 'Duplicate Message-ID'
  if (item.needs_review_reason === 'rescan_unverified') return 'Seen again after a mailbox change — please review'
  if (item.needs_review_reason === 'possible_copy') return 'Possible copy of an applied mail in another folder — please review'
  if (item.needs_review_reason === 'reference_conflict') return 'Conflicting reply references'
  if (item.needs_review_reason === 'match_changed') return 'Matched application changed — please review'
  if (item.needs_review_reason === 'weak_match' || item.match_strength === 'weak') return 'Weak match — confirm'
  if (item.needs_review_reason === 'truncated') return 'Body cut off (metadata only)'
  if (item.needs_review_reason === 'too_large' || item.kind === 'too_large') return 'Over 5 MB (metadata only)'
  if (item.needs_review_reason === 'size_unknown' || item.kind === 'size_unknown') return 'Unknown size (metadata only)'
  if (item.needs_review_reason === 'unparseable' || item.kind === 'unparseable') return 'Unparseable message'
  if (item.needs_review_reason === 'pending_model') return 'Waiting for the model check'
  if (item.needs_review_reason === 'model_unavailable') return 'Model unavailable — please review'
  if (item.needs_review_reason === 'model_contradicted') return 'Model and rules disagree'
  if (item.needs_review_reason === 'model_unconfirmed') return 'Model not sure — please review'
  if (item.needs_review_reason === 'model_guarded') return 'Conditional or process wording — please review'
  return null
}

function modelSuggestion(item: InboxEmailItem): string | null {
  if (!item.model_kind || item.model_status === 'confirmed') return null
  const label = KIND_LABELS[item.model_kind] ?? item.model_kind
  const pct = item.model_confidence != null ? ` (${Math.round(item.model_confidence * 100)}%)` : ''
  const quote = item.evidence_quote
    ? `: “${item.evidence_quote}”`
    : item.model_quote_invalid ? ' (its quote was not found in the mail)' : ''
  return `Model suggests ${label}${pct}${quote}`
}

async function fetchEffectPreview(emailId: number, body: Record<string, unknown>): Promise<EffectPreview> {
  const response = await fetch(`${API}/api/v1/auto-apply/inbox/${emailId}/preview`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  const data = await response.json().catch(() => null)
  if (!response.ok || !data?.effect_preview) {
    throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not check what this would change.')
  }
  return data.effect_preview as EffectPreview
}

type Props = {
  inboxStatus?: InboxStatusData
  onChanged: () => Promise<void> | void
}

export default function AutoApplyInbox({ inboxStatus, onChanged }: Props) {
  const [filter, setFilter] = useState<InboxFilter>('needs_review')
  const [items, setItems] = useState<InboxEmailItem[]>([])
  const [total, setTotal] = useState(0)
  const [offset, setOffset] = useState(0)
  const [loading, setLoading] = useState(false)
  const [targets, setTargets] = useState<AssignableTarget[]>([])
  const [busyId, setBusyId] = useState<number | null>(null)
  const [pendingConfirm, setPendingConfirm] = useState<PendingConfirmation | null>(null)
  const [errorMsg, setErrorMsg] = useState('')
  const pageSize = 20

  // H2: one abortable list request per (tab, offset); responses of superseded requests are ignored.
  const listRequest = useRef(new LatestRequest())
  // Round 5 (5.8): a finished mutation refreshes the tab and page shown now, not the ones it started on.
  const view = useRef(new InboxViewTracker<InboxFilter>('needs_review'))

  const loadInbox = useCallback(async (nextOffset: number, nextFilter: InboxFilter) => {
    view.current.request(nextFilter, nextOffset)
    const request = listRequest.current.start()
    setLoading(true)
    try {
      // H1: after a mutation the list can shrink; a page past the end is clamped to the last page.
      const page = await loadClampedPage(async pageOffset => {
        const params = new URLSearchParams({
          filter: nextFilter,
          offset: String(pageOffset),
          limit: String(pageSize),
        })
        const response = await fetch(`${API}/api/v1/auto-apply/inbox?${params.toString()}`, {
          cache: 'no-store',
          signal: request.signal,
        })
        if (!response.ok) throw new Error('Could not load inbox emails.')
        const data: { items?: InboxEmailItem[]; total?: number } = await response.json()
        return { items: data.items ?? [], total: data.total ?? 0 }
      }, nextOffset, pageSize)
      if (!request.isCurrent()) return
      view.current.settle(nextFilter, page.offset)
      setItems(page.items)
      setTotal(page.total)
      setOffset(page.offset)
      setErrorMsg('')
    } catch (error) {
      if (!request.isCurrent()) return
      setErrorMsg(error instanceof Error ? error.message : 'Could not load inbox emails.')
    } finally {
      if (request.isCurrent()) setLoading(false)
    }
  }, [])

  const loadTargets = useCallback(async (signal?: AbortSignal) => {
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/inbox/targets`, {
        cache: 'no-store',
        signal,
      })
      if (!response.ok) return
      const data: { items: AssignableTarget[] } = await response.json()
      setTargets(data.items ?? [])
    } catch {
      // Optional selector list; keep empty on transient error.
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const requests = listRequest.current
    void loadInbox(0, filter)
    void loadTargets(controller.signal)
    return () => {
      controller.abort()
      requests.abort()
    }
  }, [filter, loadInbox, loadTargets])

  async function mutateEmail(emailId: number, body: Record<string, unknown>) {
    setBusyId(emailId)
    setErrorMsg('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/inbox/${emailId}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not update email.')
      }
      setPendingConfirm(prev => (prev?.emailId === emailId ? null : prev))
      const shown = view.current.current
      await Promise.all([loadInbox(shown.offset, shown.filter), onChanged()])
    } catch (error) {
      setErrorMsg(error instanceof Error ? error.message : 'Could not update email.')
    } finally {
      setBusyId(null)
    }
  }

  // H3 / E3: the confirmation text is the server's own description of what would change.
  async function askConfirmation(emailId: number, previewBody: Record<string, unknown>, body: Record<string, unknown>) {
    setBusyId(emailId)
    setErrorMsg('')
    try {
      const preview = await fetchEffectPreview(emailId, previewBody)
      setPendingConfirm({ emailId, summary: preview.text, body })
    } catch (error) {
      setErrorMsg(error instanceof Error ? error.message : 'Could not check what this would change.')
    } finally {
      setBusyId(null)
    }
  }

  function handleKindChange(item: InboxEmailItem, nextKind: UserEmailKind) {
    const hasTarget =
      item.auto_application_id !== null ||
      item.job_id !== null ||
      item.external_application_id !== null
    if (requiresConfirmation(item, nextKind, hasTarget)) {
      void askConfirmation(item.id, { kind: nextKind }, { kind: nextKind, confirm: true })
      return
    }
    void mutateEmail(item.id, { kind: nextKind })
  }

  function handleAssign(item: InboxEmailItem, selectedKey: string) {
    const found = targets.find(t => t.key === selectedKey)
    if (!found) return
    const appPayload = singleTargetPayload(found)
    if (!appPayload) return
    if (requiresConfirmation(item, item.kind, true)) {
      void askConfirmation(item.id, { application: appPayload }, { application: appPayload, confirm: true })
      return
    }
    void mutateEmail(item.id, { application: appPayload })
  }

  function handleConfirmSuggestion(item: InboxEmailItem) {
    if (item.effect_preview) {
      setPendingConfirm({ emailId: item.id, summary: item.effect_preview.text, body: { confirm: true } })
      return
    }
    void askConfirmation(item.id, {}, { confirm: true })
  }

  const counts = inboxStatus?.counts ?? { total: 0, needs_review: 0, unmatched: 0, action_needed: 0 }
  const tabs: { value: InboxFilter; label: string }[] = [
    { value: 'needs_review', label: `Needs review (${counts.needs_review})` },
    { value: 'action_needed', label: `Action needed (${counts.action_needed})` },
    { value: 'unmatched', label: `Unmatched (${counts.unmatched})` },
    { value: 'all', label: `All (${counts.total})` },
  ]

  return (
    <div className="auto-apply-activity auto-apply-inbox">
      <div className="auto-apply-activity-head">
        <h3>Application inbox</h3>
        <button
          type="button"
          className="text-button"
          disabled={loading}
          onClick={() => void Promise.all([loadInbox(offset, filter), loadTargets(), onChanged()])}
        >
          {loading ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>

      <div className="auto-apply-filters" role="tablist" aria-label="Filter application inbox">
        {tabs.map(tab => (
          <button
            key={tab.value}
            type="button"
            role="tab"
            aria-selected={filter === tab.value}
            className={filter === tab.value ? 'active' : ''}
            onClick={() => {
              setFilter(tab.value)
              setOffset(0)
            }}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {errorMsg && <p className="settings-error" role="alert">{errorMsg}</p>}

      {items.length === 0 ? (
        <p className="settings-note auto-apply-empty">No employer emails in this view.</p>
      ) : (
        <ul className="auto-apply-list">
          {items.map(item => {
            const busy = busyId === item.id
            const currentTargetKey = targetKeyForEmail(item)
            const reviewReason = formatReviewReason(item)
            const hasTarget =
              item.auto_application_id !== null ||
              item.job_id !== null ||
              item.external_application_id !== null
            const canConfirmSuggestion =
              !item.ignored &&
              !item.applied &&
              item.resolved_by === 'auto' &&
              hasTarget &&
              EFFECT_CONFIRM_KINDS.has(item.kind) &&
              (item.confidence < MIN_CONFIDENCE || item.match_strength === 'weak' || Boolean(item.needs_review_reason))
            const confirmPrompt = pendingConfirm?.emailId === item.id ? pendingConfirm : null
            const kindChoices = item.ignored || item.resolved_by === 'user' ? [] : disagreeingKindChoices(item)
            const suggestion = kindChoices.length ? null : modelSuggestion(item)
            const kindValue = KIND_OPTIONS.some(opt => opt.value === item.kind) ? item.kind : 'other'

            return (
              <li key={item.id} className="auto-apply-item auto-apply-inbox-item">
                <div className="auto-apply-item-main">
                  <div className="auto-apply-item-title">
                    <strong>{item.subject || '(No subject)'}</strong>
                    <span className="auto-apply-company">{item.from_address}</span>
                  </div>
                  <div className="auto-apply-item-meta">
                    <span className={`auto-apply-chip auto-apply-inbox-chip-${item.kind}`}>
                      {item.label}
                    </span>
                    <span className="auto-apply-tag">
                      {Math.round(item.confidence * 100)}%
                    </span>
                    {reviewReason && (
                      <span className="auto-apply-tag">{reviewReason}</span>
                    )}
                    {item.resolved_by === 'user' && (
                      <span className="auto-apply-tag">reviewed</span>
                    )}
                    {item.job_id !== null ? (
                      <a className="auto-apply-inbox-link" href={`/jobs/${item.job_id}`}>
                        {item.application_label || `Job #${item.job_id}`}
                      </a>
                    ) : item.application_label ? (
                      <span className="auto-apply-tag">
                        {item.application_label}
                        {item.suggested_status ? ` · Suggested: ${item.suggested_status}` : ''}
                      </span>
                    ) : (
                      <span className="auto-apply-tag">Unmatched</span>
                    )}
                    <span className="auto-apply-time">{formatDate(item.received_at)}</span>
                  </div>
                  {item.snippet && (
                    <p className="auto-apply-reason auto-apply-inbox-snippet">{item.snippet}</p>
                  )}
                  {suggestion && (
                    <p className="settings-note auto-apply-inbox-model">{suggestion}</p>
                  )}
                  {kindChoices.length > 0 && (
                    <div className="auto-apply-inbox-choices" role="group" aria-label="Rules and model disagree">
                      <span className="settings-note">
                        Rules and model disagree
                        {item.evidence_quote ? <> (model quotes “{item.evidence_quote}”)</> : null}. Which is it?
                      </span>
                      {kindChoices.map(choice => (
                        <button
                          key={choice.source}
                          type="button"
                          className="auto-apply-secondary-btn"
                          disabled={busy}
                          onClick={() => handleKindChange(item, choice.kind as UserEmailKind)}
                        >
                          {choice.source === 'rules' ? 'Rules' : 'Model'}: {KIND_LABELS[choice.kind] ?? choice.kind}
                        </button>
                      ))}
                    </div>
                  )}
                  {confirmPrompt && (
                    <div className="auto-apply-inbox-confirm" role="region" aria-label="Confirm stage change">
                      <span className="settings-note">{confirmPrompt.summary}</span>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void mutateEmail(item.id, confirmPrompt.body)}
                      >
                        Confirm
                      </button>
                      <button
                        type="button"
                        className="text-button"
                        disabled={busy}
                        onClick={() => setPendingConfirm(null)}
                      >
                        Cancel
                      </button>
                    </div>
                  )}
                </div>

                <div className="auto-apply-inbox-controls">
                  {canConfirmSuggestion && !confirmPrompt && kindChoices.length === 0 && (
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => handleConfirmSuggestion(item)}
                    >
                      Apply suggestion…
                    </button>
                  )}

                  <select
                    aria-label="Classify email"
                    className="auto-apply-select"
                    value={kindValue}
                    disabled={busy}
                    onChange={event => handleKindChange(item, event.target.value as UserEmailKind)}
                  >
                    {KIND_OPTIONS.map(opt => (
                      <option key={opt.value} value={opt.value}>{opt.label}</option>
                    ))}
                  </select>

                  <select
                    aria-label="Assign application"
                    className="auto-apply-select"
                    value={targets.some(t => t.key === currentTargetKey) ? currentTargetKey : ''}
                    disabled={busy}
                    onChange={event => handleAssign(item, event.target.value)}
                  >
                    <option value="">{item.application_label ? 'Reassign…' : 'Assign application…'}</option>
                    {targets.map(target => (
                      <option key={target.key} value={target.key}>{target.label}</option>
                    ))}
                  </select>

                  {item.can_undo && (
                    <button
                      type="button"
                      className="auto-apply-secondary-btn"
                      disabled={busy}
                      onClick={() => void mutateEmail(item.id, { undo: true })}
                    >
                      Not right? Undo
                    </button>
                  )}

                  <button
                    type="button"
                    className="auto-apply-secondary-btn"
                    disabled={busy}
                    onClick={() => void mutateEmail(item.id, { ignore: true })}
                  >
                    Ignore
                  </button>
                </div>
              </li>
            )
          })}
        </ul>
      )}

      {total > pageSize && (
        <div className="auto-apply-pager">
          <button
            type="button"
            disabled={offset === 0 || loading}
            onClick={() => void loadInbox(Math.max(0, offset - pageSize), filter)}
          >
            Previous
          </button>
          <span className="settings-note">
            Showing {offset + 1}–{Math.min(offset + pageSize, total)} of {total}
          </span>
          <button
            type="button"
            disabled={offset + pageSize >= total || loading}
            onClick={() => void loadInbox(offset + pageSize, filter)}
          >
            Next
          </button>
        </div>
      )}
    </div>
  )
}
