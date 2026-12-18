export type AutoApplyMode = 'dry_run' | 'live'
export type Channel = 'email' | 'form'
export type WorkspaceTab = 'queue' | 'inbox' | 'settings'
export type WorkspaceLane = 'needs_you' | 'in_progress' | 'sent' | 'skipped' | 'dry_run'
export type NotificationStatus = 'sent' | 'skipped' | 'pending' | 'not_configured' | 'failed'

export type LedgerState =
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

export type AutoApplicationIssue = {
  title: string
  action: string
  tone: 'ok' | 'info' | 'warn' | 'error' | 'muted'
  detail: string | null
}

export type DocumentSummaryEntry = {
  filename: string
  pages: number | null
  pdf_available: boolean
  pdf_verified: boolean
  pdf_issues: number
  pdf_url: string | null
  download_url: string | null
}

export type AutoApplicationItem = {
  id: number
  job_id: number | null
  job_title: string | null
  company_name: string | null
  channel: Channel
  target: string
  apply_url?: string | null
  mode: AutoApplyMode
  state: LedgerState
  blocker?: string | null
  planned_score?: number | null
  language?: string | null
  send_attempted: boolean
  reason: string | null
  reason_code?: string | null
  issue?: AutoApplicationIssue | null
  attempts: number
  next_attempt_at: string | null
  created_at: string
  updated_at: string
  sent_at: string | null
  notified_at: string | null
  notification_status: NotificationStatus | null
  message_id?: string | null
  has_documents?: boolean
  documents_summary?: {
    cv?: DocumentSummaryEntry | null
    letter?: DocumentSummaryEntry | null
  } | null
  stale_inputs?: boolean
  has_user_edits?: boolean
  can_regenerate?: boolean
  can_rerender?: boolean
  can_recheck?: boolean
  last_event?: { at: string; kind: string; text: string } | null
  log?: Array<{ at: string; kind: string; text: string }>
}

export type LanesSummary = {
  needs_you: number
  needs_you_groups: {
    uncertain: number
    awaiting_approval: number
    needs_manual: number
  }
  in_progress: number
  sent: number
  skipped: number
  dry_run: number
}

export type RecheckScan = {
  running: boolean
  checked: number
  queued: number
  mode: AutoApplyMode
  blockers?: string[] | null
}

export type StaleSummary = {
  count: number
  hand_edited: number
  mode: AutoApplyMode
}

export type NeedsYouGroupKey = 'uncertain' | 'awaiting_approval' | 'needs_manual'

export type NeedsYouGroup = {
  key: NeedsYouGroupKey
  label: string
  hint: string
  items: AutoApplicationItem[]
}

export type HashRoute = {
  tab: WorkspaceTab
  lane: WorkspaceLane
  selectedId: number | null
}

export const BLOCKER_LABELS: Record<string, string> = {
  documents: 'PDF layout',
  findings: 'Document findings',
  draft: 'Unverified draft',
  captcha: 'CAPTCHA',
  form: 'Open to complete',
  channel: 'Unclear route',
  language: 'Unclear language',
  base_cv: 'Missing base CV',
  edits: 'Hand-edited',
  combined_pdf: 'Single PDF required',
  website: 'Website form',
  bounced: 'Bounced email',
  other: 'Other',
}

export const BLOCKER_GUIDANCE: Record<string, string> = {
  documents: 'Check the PDF preview or re-render. Radius repairs AI layout issues once per input version.',
  draft: 'Run full preparation from the job page so Radius can verify a replacement draft.',
  findings: 'Review the flagged document findings or re-render if a check was cleared.',
  base_cv: 'Confirm a base CV in this language under Profile, then re-evaluate.',
  edits: 'Keep your hand edits and use live approval to review before sending.',
  form: 'Open the employer link to finish applying, or turn on website automation in Configuration.',
  captcha: 'Open the employer portal to complete verification and submit manually.',
  website: 'Check the employer portal for any saved progress before continuing.',
  channel: 'Re-evaluate to resolve newly enabled channels, or open the posting link directly.',
  language: 'Re-evaluate after language detection improvements, or open the posting manually.',
  combined_pdf: 'Combine the CV and cover letter into a single PDF and apply manually.',
  bounced: 'Verify the employer email address before attempting again.',
}

export const RECHECKABLE_BLOCKERS = new Set([
  'form',
  'channel',
  'documents',
  'draft',
  'findings',
  'base_cv',
  'language',
  'edits',
  'combined_pdf',
])

const LANE_SLUGS: Record<WorkspaceLane, string> = {
  needs_you: 'needs-you',
  in_progress: 'in-progress',
  sent: 'sent',
  skipped: 'skipped',
  dry_run: 'dry-run',
}

const SLUG_TO_LANE: Record<string, WorkspaceLane> = {
  'needs-you': 'needs_you',
  needs_you: 'needs_you',
  'in-progress': 'in_progress',
  in_progress: 'in_progress',
  sent: 'sent',
  skipped: 'skipped',
  'not-auto-applied': 'skipped',
  'dry-run': 'dry_run',
  dry_run: 'dry_run',
}

export function parseWorkspaceHash(rawHash: string): HashRoute {
  const cleaned = (rawHash || '').replace(/^#/, '').trim()
  if (!cleaned) {
    return { tab: 'queue', lane: 'needs_you', selectedId: null }
  }
  const parts = cleaned.split('/').filter(Boolean)
  const head = (parts[0] || '').toLowerCase()
  if (head === 'inbox') {
    return { tab: 'inbox', lane: 'needs_you', selectedId: null }
  }
  if (head === 'settings' || head === 'config') {
    return { tab: 'settings', lane: 'needs_you', selectedId: null }
  }
  const lanePart = head === 'queue' ? (parts[1] || '').toLowerCase() : head
  const idPart = head === 'queue' ? parts[2] : parts[1]
  const lane: WorkspaceLane = SLUG_TO_LANE[lanePart] ?? 'needs_you'
  const parsedId = idPart && /^\d+$/.test(idPart) ? Number(idPart) : null
  return {
    tab: 'queue',
    lane,
    selectedId: parsedId && parsedId > 0 ? parsedId : null,
  }
}

export function buildWorkspaceHash(
  tab: WorkspaceTab,
  lane: WorkspaceLane = 'needs_you',
  selectedId: number | null = null,
): string {
  if (tab === 'inbox') return '#inbox'
  if (tab === 'settings') return '#settings'
  const slug = LANE_SLUGS[lane] ?? 'needs-you'
  if (selectedId != null && selectedId > 0) {
    return `#queue/${slug}/${selectedId}`
  }
  return lane === 'needs_you' ? '#queue' : `#queue/${slug}`
}

export type AutoApplyOrigin = {
  fromAutoApply: boolean
  viaJob: boolean
  returnHref: string
  returnHash: string | null
}

export function buildAutoApplyReturnHref(rawReturn?: string | null): string {
  const trimmed = (rawReturn || '').trim()
  if (!trimmed) return '/auto-apply'
  const parsed = parseWorkspaceHash(trimmed)
  const canonical = buildWorkspaceHash(parsed.tab, parsed.lane, parsed.selectedId)
  return `/auto-apply${canonical}`
}

export function buildAutoApplyJobHref(
  jobId: number,
  returnHash: string,
  profileId?: number | null,
): string {
  const params = new URLSearchParams()
  if (profileId != null && profileId > 0) params.set('profile_id', String(profileId))
  params.set('from', 'auto-apply')
  const parsed = parseWorkspaceHash(returnHash)
  params.set('return', buildWorkspaceHash(parsed.tab, parsed.lane, parsed.selectedId))
  return `/jobs/${jobId}?${params.toString()}`
}

export function buildAutoApplyEditDocsHref(
  jobId: number,
  returnHash: string,
  profileId?: number | null,
): string {
  const params = new URLSearchParams()
  if (profileId != null && profileId > 0) params.set('profile_id', String(profileId))
  params.set('from', 'auto-apply')
  const parsed = parseWorkspaceHash(returnHash)
  params.set('return', buildWorkspaceHash(parsed.tab, parsed.lane, parsed.selectedId))
  return `/jobs/${jobId}/apply?${params.toString()}`
}

export function parseAutoApplyOrigin(search: string): AutoApplyOrigin {
  const params = new URLSearchParams(search)
  if (params.get('from') !== 'auto-apply') {
    return { fromAutoApply: false, viaJob: false, returnHref: '/auto-apply', returnHash: null }
  }
  const rawReturn = (params.get('return') || '').trim()
  if (!rawReturn) {
    return {
      fromAutoApply: true,
      viaJob: params.get('via') === 'job',
      returnHref: '/auto-apply',
      returnHash: null,
    }
  }
  const parsed = parseWorkspaceHash(rawReturn)
  const returnHash = buildWorkspaceHash(parsed.tab, parsed.lane, parsed.selectedId)
  return {
    fromAutoApply: true,
    viaJob: params.get('via') === 'job',
    returnHref: `/auto-apply${returnHash}`,
    returnHash,
  }
}

export function buildJobApplyHref(
  jobId: number,
  profileId: number | null,
  currentSearch: string,
): string {
  const params = new URLSearchParams()
  if (profileId != null && profileId > 0) params.set('profile_id', String(profileId))
  const current = new URLSearchParams(currentSearch)
  const from = current.get('from')
  if (from === 'auto-apply') {
    params.set('from', 'auto-apply')
    const rawReturn = (current.get('return') || '').trim()
    if (rawReturn) {
      const parsed = parseWorkspaceHash(rawReturn)
      params.set('return', buildWorkspaceHash(parsed.tab, parsed.lane, parsed.selectedId))
    }
    params.set('via', 'job')
  } else if (from === 'applications') {
    params.set('from', 'applications')
    for (const key of ['profile_ids', 'status', 'statuses']) {
      const value = current.get(key)
      if (value !== null) params.set(key, value)
    }
  } else if (from === 'discover') {
    params.set('from', 'discover')
  }
  const query = params.toString()
  return `/jobs/${jobId}/apply${query ? `?${query}` : ''}`
}

export function shouldPushInspectorHistory(
  currentSelectedId: number | null,
  nextSelectedId: number | null,
  explicitReplace = false,
): boolean {
  if (explicitReplace) return false
  return currentSelectedId === null && nextSelectedId !== null
}

export function groupNeedsYouItems(items: AutoApplicationItem[]): NeedsYouGroup[] {
  const uncertain: AutoApplicationItem[] = []
  const awaiting: AutoApplicationItem[] = []
  const manual: AutoApplicationItem[] = []

  for (const item of items) {
    if (item.state === 'uncertain') uncertain.push(item)
    else if (item.state === 'awaiting_approval') awaiting.push(item)
    else manual.push(item)
  }

  const groups: NeedsYouGroup[] = []
  if (uncertain.length > 0) {
    groups.push({
      key: 'uncertain',
      label: 'Confirm outcome',
      hint: 'Check whether these actually went out',
      items: uncertain,
    })
  }
  if (awaiting.length > 0) {
    groups.push({
      key: 'awaiting_approval',
      label: 'Approve & send',
      hint: 'Prepared PDFs ready for your go-ahead',
      items: awaiting,
    })
  }
  if (manual.length > 0) {
    groups.push({
      key: 'needs_manual',
      label: 'Finish by hand',
      hint: 'Paused or needs your input on the portal',
      items: manual,
    })
  }
  return groups
}

export function resolveSelectedId(items: AutoApplicationItem[], currentId: number | null): number | null {
  if (items.length === 0) return null
  if (currentId != null && items.some(item => item.id === currentId)) {
    return currentId
  }
  return items[0].id
}

const USER_SKIPPABLE_STATES = new Set(['queued', 'preparing', 'awaiting_approval', 'ready', 'needs_manual', 'dry_run_done'])

/** Unsent rows the applicant can mark Not interested (mirrored in Journey). */
export function userSkippable(item: Pick<AutoApplicationItem, 'state' | 'send_attempted'>): boolean {
  return USER_SKIPPABLE_STATES.has(item.state) && !item.send_attempted
}

export function pickNextSelection(items: AutoApplicationItem[], removedId: number): number | null {
  const index = items.findIndex(item => item.id === removedId)
  if (index === -1) return items[0]?.id ?? null
  const remaining = items.filter(item => item.id !== removedId)
  if (remaining.length === 0) return null
  return remaining[Math.min(index, remaining.length - 1)].id
}

export function formatRelativeTime(iso: string | null | undefined, nowMs = Date.now()): string {
  if (!iso) return ''
  const date = new Date(iso)
  const ts = date.getTime()
  if (Number.isNaN(ts)) return ''
  const diffSec = Math.round((nowMs - ts) / 1000)
  if (diffSec < 60) return 'just now'
  const diffMin = Math.round(diffSec / 60)
  if (diffMin < 60) return `${diffMin}m ago`
  const diffHr = Math.round(diffMin / 60)
  if (diffHr < 24) return `${diffHr}h ago`
  const diffDays = Math.round(diffHr / 24)
  if (diffDays < 14) return `${diffDays}d ago`
  return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
}

const FALLBACK_REASON_TITLES: Record<string, string> = {
  very_fitting_manual: 'Great match — kept for you',
  ambiguous_channel: 'Unclear application route',
  channel_disabled: 'Channel turned off',
  bounced: 'Email bounced',
  form_ready: 'Ready to finish on website',
  match_ineligible: 'Does not meet must-haves',
  score_below_min: 'Below minimum score',
  job_filtered: 'Filtered out',
  match_requires_verification: 'Needs a fact check first',
  already_in_ledger: 'Already handled',
  already_tracked: 'Already in Journey',
  skipped_by_user: 'Not interested',
  job_inactive: 'Posting closed',
  posting_unavailable: 'Posting closed on portal',
  posting_language_unsupported: 'Unsupported posting language',
  company_cooldown: 'Company cooldown active',
  company_active_radius: 'Active in Journey',
  company_active_sheet: 'Active in tracking sheet',
  company_active_ledger: 'Another role in progress',
  outside_send_window: 'Waiting for sending hours (07:00–22:00)',
}

export function getItemIssue(item: AutoApplicationItem): AutoApplicationIssue {
  if (item.issue && item.issue.title) {
    return item.issue
  }
  const reason = (item.reason || '').trim()
  if (reason && FALLBACK_REASON_TITLES[reason]) {
    return {
      title: FALLBACK_REASON_TITLES[reason],
      action: '',
      tone: item.state === 'skipped' ? 'muted' : item.state === 'needs_manual' ? 'warn' : 'info',
      detail: null,
    }
  }
  if (item.state === 'awaiting_approval') {
    if (item.stale_inputs) {
      return {
        title: item.has_user_edits
          ? 'Profile changed — update hand-edited documents'
          : 'Profile changed — regenerate before approving',
        action: item.has_user_edits
          ? 'Your profile changed after these documents were prepared. Open Edit documents to update or regenerate your hand edits before approving.'
          : 'Your profile or base CV changed after these documents were prepared. Regenerate to update them before approving.',
        tone: 'warn',
        detail: reason || null,
      }
    }
    return {
      title: reason.startsWith('Review before approving:') ? 'Review flagged documents before sending' : 'Ready for your approval',
      action: 'Review the prepared documents and approve to send.',
      tone: reason.startsWith('Review before approving:') ? 'error' : 'info',
      detail: reason || null,
    }
  }
  if (item.state === 'uncertain') {
    return {
      title: 'Confirm whether this went out',
      action: 'Check your sent mail or employer portal before retrying.',
      tone: 'warn',
      detail: reason || null,
    }
  }
  if (item.state === 'sent') {
    return {
      title: item.channel === 'email' ? 'Sent by email' : 'Submitted on website',
      action: 'Recorded with a send receipt.',
      tone: 'ok',
      detail: null,
    }
  }
  return {
    title: reason || item.state.replaceAll('_', ' '),
    action: '',
    tone: item.state === 'needs_manual' ? 'warn' : item.state === 'failed' ? 'error' : 'muted',
    detail: null,
  }
}

export function totalPdfIssues(item: AutoApplicationItem): number {
  const cvIssues = item.documents_summary?.cv?.pdf_issues ?? 0
  const letterIssues = item.documents_summary?.letter?.pdf_issues ?? 0
  return cvIssues + letterIssues
}
