import type { Application, ApplicationStatus } from './applications'

export type BucketKey = 'review' | 'needs-you' | 'to-apply' | 'applied' | 'interview' | 'offer' | 'archive' | 'all'

export const journeyBuckets: ReadonlyArray<{ key: BucketKey; label: string; statuses: ApplicationStatus[] }> = [
  { key: 'review', label: 'To review', statuses: ['new'] },
  { key: 'needs-you', label: 'Needs you', statuses: ['new', 'open', 'in_gots_hand'] },
  { key: 'to-apply', label: 'To apply', statuses: ['open', 'in_gots_hand'] },
  { key: 'applied', label: 'Applied', statuses: ['waiting_for_reply', 'automated_application'] },
  { key: 'interview', label: 'Interview', statuses: ['interview'] },
  { key: 'offer', label: 'Offer', statuses: ['accepted'] },
  { key: 'archive', label: 'Archive', statuses: ['not_interested', 'rejected', 'closed'] },
  { key: 'all', label: 'All', statuses: [] },
]

export const stageChoices: ReadonlyArray<{ value: ApplicationStatus; label: string }> = [
  { value: 'new', label: 'To review' },
  { value: 'open', label: 'To apply' },
  { value: 'waiting_for_reply', label: 'Applied' },
  { value: 'interview', label: 'Interview' },
  { value: 'accepted', label: 'Offer' },
  { value: 'rejected', label: 'Rejected' },
  { value: 'not_interested', label: 'Not interested' },
]

export const bucketHelp: Record<BucketKey, string> = {
  review: 'Jobs Radius found that match your profile, plus any auto-apply items needing approval or manual intervention. Move the ones you want to apply to into To apply, swipe left on the rest.',
  'needs-you': 'Jobs auto-apply could not finish alone: approve them, confirm a send or apply yourself. They are also in To review or To apply.',
  'to-apply': 'Jobs you want to apply to. Prepare documents, then mark them as applied once you have sent them.',
  applied: 'Applications you or auto-apply sent. Interview and rejection emails from the employer can move them on.',
  interview: 'You have been invited to talk. Move a job to Offer or Rejected when you hear back.',
  offer: 'Offers you received.',
  archive: 'Jobs you dismissed, applications that were rejected and postings that were taken down.',
  all: 'Every job in your Journey, in any stage.',
}

export const stageHelp: Record<ApplicationStatus, string> = {
  new: 'Radius matched it to your profile; you have not decided yet.',
  open: 'You want to apply.',
  in_gots_hand: 'You want to apply.',
  waiting_for_reply: 'Sent; waiting for the employer.',
  automated_application: 'Sent by auto-apply; waiting for the employer.',
  interview: 'The employer invited you to an interview.',
  accepted: 'You received an offer.',
  rejected: 'The employer said no, or the posting closed after you applied.',
  not_interested: 'You dismissed it.',
  closed: 'The posting was taken down before you applied.',
}

export type StageReason = {
  by: 'you' | 'match' | 'posting_closed' | 'email' | 'auto_apply' | 'import'
  at: string | null
  from: ApplicationStatus | null
  subject?: string
  confirmed?: boolean
  auto_state?: string
}

export function stageReasonText(reason: StageReason | null | undefined, status: ApplicationStatus) {
  if (!reason) return null
  switch (reason.by) {
    case 'match': return 'Radius added it because it matches your profile'
    case 'posting_closed': return status === 'rejected'
      ? 'The posting was taken down after you applied, so Radius moved it to Rejected'
      : 'The posting was taken down, so Radius archived it'
    case 'email': return reason.confirmed
      ? `You confirmed the email “${reason.subject ?? ''}”`
      : `Moved by the email “${reason.subject ?? ''}”`
    case 'auto_apply':
      if (status === 'new') {
        if (reason.auto_state === 'awaiting_approval') return 'Auto-apply prepared this application and is waiting for your approval'
        if (reason.auto_state === 'uncertain') return 'Auto-apply started sending; confirm whether it went out'
        if (reason.auto_state === 'failed') return 'Auto-apply failed; review and apply manually'
        return 'Auto-apply needs manual intervention'
      }
      return 'Auto-apply sent the application'
    case 'import': return 'Imported from your applications sheet'
    default: return reason.from && reason.from !== status && stageLabel(reason.from) !== stageLabel(status)
      ? `You moved it here from ${stageLabel(reason.from)}`
      : 'You set this stage'
  }
}

const stageLabels: Record<ApplicationStatus, string> = {
  new: 'To review', open: 'To apply', in_gots_hand: 'To apply', waiting_for_reply: 'Applied',
  automated_application: 'Auto-applied', interview: 'Interview', accepted: 'Offer',
  rejected: 'Rejected', not_interested: 'Not interested', closed: 'Closed',
}

export function stageLabel(status: ApplicationStatus | null | undefined) {
  return status ? stageLabels[status] : 'To review'
}

export function bucketFor(key: string | null | undefined) {
  return journeyBuckets.find(bucket => bucket.key === key)
}

export function bucketOfStatus(status: ApplicationStatus): BucketKey {
  return journeyBuckets.find(bucket => bucket.key !== 'needs-you' && bucket.statuses.includes(status))?.key ?? 'all'
}

export function readBucket(params: URLSearchParams): BucketKey {
  const view = params.get('view')
  const direct = bucketFor(view === 'shortlist' ? 'to-apply' : view) // "shortlist" was the old name
  if (direct) return direct.key
  const legacy = params.get('statuses') ?? params.get('status')
  if (legacy === 'all' || legacy === '') return 'all'
  const first = legacy?.split(',')[0] as ApplicationStatus | undefined
  return first && stageLabels[first] ? bucketOfStatus(first) : 'review'
}

export function bucketCount(key: BucketKey, counts: Partial<Record<ApplicationStatus, number>> | undefined,
  needsYou?: number) {
  if (key === 'needs-you') return needsYou ?? null
  if (!counts) return null
  const bucket = bucketFor(key)!
  const statuses = bucket.statuses.length ? bucket.statuses : Object.keys(counts) as ApplicationStatus[]
  return statuses.reduce((sum, status) => sum + (counts[status] ?? 0), 0)
}

export type DocumentState = 'none' | 'generating' | 'failed' | 'partial' | 'outdated' | 'ready'
export type DocumentStatus = {
  state: DocumentState; cv: boolean; letter: boolean; hand_edited: boolean; updated_at: string | null
  stage?: string | null; error?: string | null
  versions?: Partial<Record<'cv' | 'letter', number>>; language?: 'en' | 'de' | null
}
export type JourneyEmail = {
  id: number; from_address: string; subject: string; received_at: string; snippet: string
  kind: 'acknowledgement' | 'rejection' | 'interview' | 'bounce' | 'other'; state: string
  applied_by?: 'auto' | 'user' | null; job_id: number | null
}
export type EmailSummary = { count: number; latest: JourneyEmail; has_suggestion?: boolean }
export type EmployerHistory = {
  last_applied_at: string; job_id: number; title: string; applied_count: number; employer: string
}
export type AutoApplySummary = {
  id: number; state: string; mode: 'dry_run' | 'live'; channel: 'email' | 'form'
  sent_at: string | null; updated_at: string | null; needs_you: boolean
}

export type JourneyRow = {
  id: number; title: string; company_name: string; location_text: string | null
  url?: string | null; salary?: string | null; employment_type?: string | null
  work_arrangement?: string | null; is_remote?: boolean; seniority?: string | null
  is_active: boolean; expired?: boolean; closed_at?: string | null
  date_posted?: string | null; first_seen_at: string; last_seen_at: string
  profile_id: number; profile_name: string
  application: Application
  profile_match?: {
    score: number; fit_tier?: string; matched_skills?: string[]
    pending?: boolean; refreshing?: boolean; unscorable?: boolean
  } | null
  documents?: DocumentStatus
  emails?: EmailSummary | null
  employer_history?: EmployerHistory | null
  auto_application?: AutoApplySummary | null
  stage_reason?: StageReason | null
}

export type JourneyPage = {
  items: JourneyRow[]; total: number; counts: Record<ApplicationStatus, number>
  needs_you_count?: number
  matching_pending?: boolean; analysis_backlog?: number
  stale_documents?: { stale_count: number; in_progress_count: number; hand_edited_count: number }
}

export const documentCopy: Record<DocumentState, { label: string; tone: 'muted' | 'busy' | 'ok' | 'warn' | 'error' }> = {
  none: { label: 'No documents', tone: 'muted' },
  generating: { label: 'Generating…', tone: 'busy' },
  failed: { label: 'Generation failed', tone: 'error' },
  partial: { label: 'One document', tone: 'warn' },
  outdated: { label: 'Documents outdated', tone: 'warn' },
  ready: { label: 'CV & letter ready', tone: 'ok' },
}

export function documentLabel(status: DocumentStatus | undefined) {
  if (!status) return documentCopy.none.label
  if (status.state === 'partial') return status.cv ? 'CV only' : 'Letter only'
  return documentCopy[status.state].label
}

const autoApplyCopy: Record<string, string> = {
  queued: 'Auto-apply queued', preparing: 'Auto-apply preparing', awaiting_approval: 'Auto-apply: approve',
  ready: 'Auto-apply ready', sending: 'Auto-apply sending', sent: 'Auto-applied',
  dry_run_done: 'Dry run done', needs_manual: 'Auto-apply: needs you', failed: 'Auto-apply failed',
  uncertain: 'Auto-apply: check send',
}

export function autoApplyLabel(summary: Pick<AutoApplySummary, 'state'> | null | undefined) {
  return summary ? autoApplyCopy[summary.state] ?? 'Auto-apply' : null
}

export const emailKindLabel: Record<JourneyEmail['kind'], string> = {
  acknowledgement: 'Received', rejection: 'Rejection', interview: 'Interview', bounce: 'Bounced', other: 'Email',
}

export function mailBadgeMeta(summary: EmailSummary | null | undefined) {
  if (!summary || summary.count <= 0) return null
  const latest = summary.latest
  const hasSuggestion = Boolean(summary.has_suggestion || latest?.state === 'suggested')
  const kind = latest?.kind ?? 'other'
  const countLabel = `${summary.count} ${summary.count === 1 ? 'email' : 'emails'}`
  const kindLabel = emailKindLabel[kind] ?? 'Email'
  const subject = latest?.subject?.trim()
  const detail = subject ? `${kindLabel}: ${subject}` : kindLabel
  const suffix = hasSuggestion ? ' (needs confirmation)' : ''
  return {
    count: summary.count,
    kind,
    hasSuggestion,
    title: `${countLabel} · ${detail}${suffix}`,
    ariaLabel: `${countLabel} detected, latest ${detail}${suffix}`,
  }
}

const shortDate = new Intl.DateTimeFormat('en', { day: 'numeric', month: 'short' })
const longDate = new Intl.DateTimeFormat('en', { day: 'numeric', month: 'short', year: 'numeric' })

export function relativeDate(value: string | null | undefined, now = Date.now()) {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const days = Math.floor((now - date.getTime()) / 86_400_000)
  if (days <= 0) return 'Today'
  if (days === 1) return 'Yesterday'
  if (days < 7) return `${days}d ago`
  return date.getFullYear() === new Date(now).getFullYear() ? shortDate.format(date) : longDate.format(date)
}

export function rowUpdatedAt(row: Pick<JourneyRow, 'application' | 'last_seen_at' | 'first_seen_at'>) {
  return row.application?.updated_at ?? row.last_seen_at ?? row.first_seen_at
}

export function rowIsBusy(row: JourneyRow) {
  return row.documents?.state === 'generating' || row.profile_match?.pending === true
    || row.profile_match?.refreshing === true
    || ['queued', 'preparing', 'sending'].includes(row.auto_application?.state ?? '')
}

export function journeyListUrl(api: string, profileKey: string, bucket: BucketKey, sort: string, offset: number,
  search: string, limit: number) {
  const statuses = bucketFor(bucket)?.statuses ?? []
  const query = new URLSearchParams({
    profile_ids: profileKey, statuses: statuses.length ? statuses.join(',') : 'all', sort,
    offset: String(offset), limit: String(limit),
  })
  if (bucket === 'needs-you') query.set('needs_you', 'true')
  if (search) query.set('q', search)
  return `${api}/api/v1/applications?${query}`
}

export function jobDetailUrl(api: string, jobId: number, profileId: number | null | undefined) {
  return `${api}/api/v1/jobs/${jobId}${profileId ? `?profile_id=${profileId}` : ''}`
}

export function applyStageToPage(page: JourneyPage, statuses: readonly ApplicationStatus[], application: Application): JourneyPage {
  const index = page.items.findIndex(row => row.id === application.job_id && row.profile_id === application.profile_id)
  if (index < 0) return page
  const before = page.items[index].application?.status ?? 'new'
  const stays = !statuses.length || statuses.includes(application.status)
  const counts = before === application.status ? page.counts : {
    ...page.counts,
    [before]: Math.max(0, (page.counts[before] ?? 0) - 1),
    [application.status]: (page.counts[application.status] ?? 0) + 1,
  }
  const items = stays
    ? page.items.map((row, rowIndex) => rowIndex === index ? { ...row, application, stage_reason: ownStageReason(application) } : row)
    : page.items.filter((_, rowIndex) => rowIndex !== index)
  const handled = page.needs_you_count !== undefined && page.items[index].auto_application?.needs_you
    && PRE_APPLY_STAGES.has(before) && !PRE_APPLY_STAGES.has(application.status)
  const needsYou = handled ? { needs_you_count: Math.max(0, page.needs_you_count! - 1) } : {}
  return { ...page, ...needsYou, items, counts, total: stays ? page.total : Math.max(0, page.total - 1) }
}

export function ownStageReason(application: Application): StageReason {
  return { by: 'you', at: application.updated_at, from: application.previous_status ?? null }
}

const PRE_APPLY_STAGES: ReadonlySet<ApplicationStatus> = new Set(['new', 'open', 'in_gots_hand'])
const POST_APPLY_STAGES: ReadonlySet<ApplicationStatus> = new Set(['waiting_for_reply', 'automated_application', 'interview'])

export function jobNegativeStageAction(
  status: ApplicationStatus | null | undefined,
): { status: 'not_interested' | 'rejected'; label: string } | null {
  if (!status) return null
  if (PRE_APPLY_STAGES.has(status)) return { status: 'not_interested', label: 'Mark as not interested' }
  if (POST_APPLY_STAGES.has(status)) return { status: 'rejected', label: 'Mark as rejected' }
  return null
}

export function statusesOfListUrl(url: string): ApplicationStatus[] {
  const value = new URL(url, 'http://localhost').searchParams.get('statuses')
  return !value || value === 'all' ? [] : value.split(',') as ApplicationStatus[]
}
