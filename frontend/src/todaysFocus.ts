export type FocusItem = {
  job_id: number
  title: string
  company: string | null
  status: 'new' | 'open'
  match_score: number | null
  documents_ready: boolean
  reason: string
}

export type FocusInboxAlert = {
  email_id: number
  kind: 'interview' | 'offer' | 'request'
  badge: string
  subject: string
  from_address: string
  snippet: string
  received_at: string
  job_id: number | null
  auto_application_id: number | null
  external_application_id: number | null
  title: string
  company: string | null
  reason: string
}

export type TodaysFocus = {
  items: FocusItem[]
  inbox_alerts?: FocusInboxAlert[]
  sent_today: number
  daily_target: number
  completed: boolean
}

export async function getTodaysFocus(api: string, profileId: number): Promise<TodaysFocus> {
  const response = await fetch(`${api}/api/v1/profiles/${profileId}/focus`)
  const data = await response.json() as TodaysFocus & { detail?: unknown }
  if (!response.ok) {
    throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not load today’s focus.')
  }
  return data
}

/** Ready documents go straight to review; everything else opens the role. */
export function focusHref(item: FocusItem, profileId: number): string {
  const query = new URLSearchParams({ profile_id: String(profileId) })
  if (item.documents_ready) return `/jobs/${item.job_id}/apply?${query}`
  query.set('from', 'applications')
  return `/jobs/${item.job_id}?${query}`
}

export function focusInboxHref(alert: FocusInboxAlert, profileId: number): string {
  if (alert.job_id !== null) {
    const query = new URLSearchParams({ profile_id: String(profileId), from: 'applications' })
    return `/jobs/${alert.job_id}?${query}`
  }
  return '/settings#auto-apply'
}

export function focusHeadline(focus: TodaysFocus): string {
  const alerts = focus.inbox_alerts ?? []
  if (focus.completed) return 'Today is done. Anything more is a bonus.'
  if (!focus.items.length && !alerts.length) return 'Nothing waiting. New matches will appear here.'
  if (!focus.items.length && alerts.length > 0) {
    return `${alerts.length} ${alerts.length === 1 ? 'employer reply' : 'employer replies'} waiting for you`
  }
  const remaining = Math.max(0, focus.daily_target - focus.sent_today)
  return `${remaining} ${remaining === 1 ? 'application' : 'applications'} to finish today`
}
