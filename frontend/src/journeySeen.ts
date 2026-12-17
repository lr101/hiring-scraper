import { stageLabel } from './journeyModel.ts'
import type { JourneyRow } from './journeyModel'

// "Unread" for Journey rows: what each row looked like when you last opened it. A row whose
// stage, documents, emails, auto-apply state or posting state changed since then is marked,
// like unread mail. Kept in localStorage, bounded, newest first. Rows that joined the Journey
// before tracking started (`since`) are taken as seen on first sight instead of all being "New".

export type SeenEntry = { sig: string; at: number }
export type SeenStore = { since: number; rows: Record<string, SeenEntry> }

const STORAGE_KEY = 'radius:journey-seen:v1'
export const MAX_SEEN = 3000

export type SignatureRow = Pick<JourneyRow, 'profile_id' | 'id' | 'application' | 'documents' | 'emails' | 'auto_application' | 'is_active' | 'expired' | 'first_seen_at'>

export const emptySeen = (now = Date.now()): SeenStore => ({ since: now, rows: {} })

const joinedAt = (row: SignatureRow) => Date.parse(row.application?.created_at ?? row.first_seen_at)

/** Rows never tracked that joined before tracking began: record them silently as seen. */
export const untrackedOldRows = (store: SeenStore, rows: SignatureRow[]) =>
  rows.filter(row => !store.rows[seenKey(row)] && !(joinedAt(row) > store.since))

export const seenKey = (row: Pick<JourneyRow, 'profile_id' | 'id'>) => `${row.profile_id}:${row.id}`

export function rowSignature(row: SignatureRow) {
  return [
    row.application?.status ?? 'new',
    row.documents?.state ?? 'none',
    row.emails?.count ?? 0,
    row.is_active && !row.expired ? 'open' : 'closed',
    row.auto_application?.state ?? '',
  ].join('|')
}

/** What changed since the row was last seen, or null when nothing did. */
export function changeLabel(store: SeenStore, row: SignatureRow): string | null {
  const entry = store.rows[seenKey(row)]
  if (!entry) return joinedAt(row) > store.since ? 'New' : null
  if (entry.sig === rowSignature(row)) return null
  const [status, docs, emails, open, auto] = entry.sig.split('|')
  const now = rowSignature(row).split('|')
  if (Number(now[2]) > Number(emails)) return 'New email'
  if (now[3] !== open) return now[3] === 'closed' ? 'Posting closed' : 'Reopened'
  if (now[0] !== status) return `Moved to ${stageLabel(now[0] as JourneyRow['application']['status'])}`
  if (now[1] !== docs) return now[1] === 'ready' ? 'Documents ready' : now[1] === 'failed' ? 'Documents failed' : 'Documents changed'
  if (now[4] !== auto) return 'Auto-apply update'
  return 'Updated'
}

export function markSeen(store: SeenStore, rows: SignatureRow[], now = Date.now()): SeenStore {
  let changed = false
  const next = { ...store.rows }
  for (const row of rows) {
    const sig = rowSignature(row)
    const key = seenKey(row)
    if (next[key]?.sig === sig) continue
    next[key] = { sig, at: now }
    changed = true
  }
  if (!changed) return store
  const keys = Object.keys(next)
  if (keys.length <= MAX_SEEN) return { since: store.since, rows: next }
  const kept = keys.sort((a, b) => next[b].at - next[a].at).slice(0, MAX_SEEN)
  return { since: store.since, rows: Object.fromEntries(kept.map(key => [key, next[key]])) }
}

export function loadSeen(): SeenStore | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    const value = raw ? JSON.parse(raw) as Partial<SeenStore> : null
    if (!value || typeof value.since !== 'number' || !value.rows || typeof value.rows !== 'object') return null
    return { since: value.since, rows: value.rows }
  } catch {
    return null
  }
}

export function saveSeen(store: SeenStore) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(store))
  } catch {
    // Storage full or blocked: unread marks just won't persist.
  }
}
