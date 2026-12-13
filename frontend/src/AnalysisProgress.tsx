import { useEffect, useEffectEvent, useState } from 'react'
import type { ReactNode } from 'react'
import { SettingsTileSkeleton } from './Skeleton'

export type ProgressCounts = {
  done: number; queued: number; retrying: number; failed?: number; skipped?: number; last_hour: number
  last_day?: number; out_of_reach?: number; awaiting_prerank?: number
}
type WorkerHealth = {
  at: string; stale: boolean; mode: 'paused' | 'priority' | 'normal'
  reason: string; reset_at: number | null; backoff: string[]
}
export type AnalysisProgressData = {
  postings: ProgressCounts; matches: ProgressCounts; checked_at: string
  worker?: WorkerHealth | null; oldest_match_at?: string | null
}

const count = new Intl.NumberFormat('en')
const POLL_MS = 20_000

export async function loadAnalysisProgress(base: string, profileIds: number[], signal?: AbortSignal): Promise<AnalysisProgressData> {
  const response = await fetch(`${base}/api/v1/analysis-progress?profile_ids=${profileIds.join(',')}`, { signal })
  if (!response.ok) throw new Error('Could not load matching progress.')
  return response.json()
}

function waiting(row: ProgressCounts) {
  return row.queued + row.retrying + (row.awaiting_prerank ?? 0)
}

export function remainingLabel(row: ProgressCounts): string | null {
  const left = row.queued + row.retrying - (row.out_of_reach ?? 0)
  if (!left) return null
  if (!row.last_hour) return 'starting…'
  const minutes = Math.ceil((left / row.last_hour) * 60)
  if (minutes < 60) return `about ${minutes} min left`
  const hours = minutes / 60
  return hours < 48 ? `about ${Math.round(hours)} h left` : `about ${Math.round(hours / 24)} days left`
}

function ProgressRow({ label, row, unit, paused }: { label: string; row: ProgressCounts; unit: string; paused: boolean }) {
  const failed = row.failed ?? 0
  const skipped = row.skipped ?? 0
  const awaiting = row.awaiting_prerank ?? 0
  const total = row.done + waiting(row) + failed
  const share = (value: number) => (total ? `${(value / total) * 100}%` : '0%')
  const percent = total ? Math.floor((row.done / total) * 100) : 100
  const remaining = paused ? null : remainingLabel(row)
  const parts = [`${count.format(row.done)} done`, `${count.format(row.queued)} queued`]
  if (awaiting) parts.push(`${count.format(awaiting)} waiting to be checked`)
  if (row.retrying) parts.push(`${count.format(row.retrying)} retrying later`)
  if (failed) parts.push(`${count.format(failed)} failed`)
  return <div className="analysis-progress-row">
    <div className="analysis-progress-label">
      <strong>{label}</strong>
      <span><b>{count.format(row.done)}</b> of {count.format(total)} {unit}</span>
    </div>
    <div className="analysis-progress-bar" role="progressbar" aria-label={label}
      aria-valuemin={0} aria-valuemax={total} aria-valuenow={row.done} aria-valuetext={parts.join(', ')}>
      <span className="is-done" style={{ width: share(row.done) }} />
      <span className="is-queued" style={{ width: share(row.queued + awaiting) }} />
      {row.retrying > 0 && <span className="is-retrying" style={{ width: share(row.retrying) }} />}
      {failed > 0 && <span className="is-failed" style={{ width: share(failed) }} />}
    </div>
    <p className="analysis-progress-meta">
      <span>{percent}%</span>
      <span>{parts.slice(1).join(' · ')}</span>
      {row.last_hour > 0 && <span>{count.format(row.last_hour)} in the last hour</span>}
      {remaining && <span>{remaining}</span>}
    </p>
    {(row.out_of_reach ?? 0) > 0 && <p className="analysis-progress-skipped">
      Best matches first: at {count.format(row.last_day ?? 0)} a day, the lowest-ranked {count.format(row.out_of_reach ?? 0)} will likely age out unread
    </p>}
    {skipped > 0 && <p className="analysis-progress-skipped">
      {count.format(skipped)} skipped (older, low similarity or ruled out)
    </p>}
  </div>
}

export function AnalysisProgressView({ data }: { data: AnalysisProgressData }) {
  const busy = waiting(data.postings) + waiting(data.matches) > 0
  const worker = data.worker
  const restricted = Boolean(worker && (worker.stale || worker.mode !== 'normal' || worker.backoff.length))
  const status = worker?.stale ? 'Worker heartbeat overdue'
    : worker?.mode === 'paused' ? worker.reason === 'quota' ? 'Matching paused to reserve quota' : 'Waiting for usage data'
    : worker?.backoff.length ? 'Model retry pending'
    : worker?.mode === 'priority' ? 'Priority matches only'
    : busy ? 'Working through the queue' : 'Up to date'
  return <section className="analysis-progress" aria-label="Matching progress">
    <div className="analysis-progress-head">
      <h2>Matching</h2>
      <span className={busy ? 'is-busy' : ''}>{status}</span>
    </div>
    <p className="analysis-progress-meta">
      {worker ? <span>Last worker heartbeat {new Date(worker.at).toLocaleString()}</span> : <span>Worker status unavailable</span>}
      {worker && !worker.stale && worker.backoff.length > 0 && <span>Retrying {worker.backoff.join(', ')}</span>}
      {worker && !worker.stale && worker.reset_at && <span>Quota reset {new Date(worker.reset_at * 1000).toLocaleString()}</span>}
      {data.oldest_match_at && <span>Oldest queued match {new Date(data.oldest_match_at).toLocaleString()}</span>}
    </p>
    <ProgressRow paused={restricted} label="Postings read" row={data.postings} unit="open postings" />
    <ProgressRow paused={restricted} label="Matches scored" row={data.matches} unit="profile matches" />
    <ul className="analysis-progress-legend" aria-hidden="true">
      <li className="is-done">Done</li><li className="is-queued">Queued</li><li className="is-retrying">Retrying later</li><li className="is-failed">Failed</li>
    </ul>
  </section>
}

export function MatchingStatusTile({ status, children }: { status: string; children: ReactNode }) {
  return <section className="usage-tile" aria-labelledby="matching-status-heading">
    <div className="usage-tile-head"><h2 id="matching-status-heading">Matching</h2><span>{status}</span></div>
    <p className="usage-tile-empty">{children}</p>
  </section>
}

export default function AnalysisProgress({ base, profileIds, onProgress }: {
  base: string; profileIds: number[]; onProgress?: (data: AnalysisProgressData) => void
}) {
  const [data, setData] = useState<AnalysisProgressData | null>(null)
  const [failed, setFailed] = useState(false)
  const notifyProgress = useEffectEvent((next: AnalysisProgressData) => onProgress?.(next))
  const key = profileIds.join(',')
  useEffect(() => {
    if (!key) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const tick = () => loadAnalysisProgress(base, key.split(',').map(Number), controller.signal).then(next => {
      if (controller.signal.aborted) return
      setData(next)
      setFailed(false)
      notifyProgress(next)
      if (waiting(next.postings) + waiting(next.matches) > 0) timer = setTimeout(tick, POLL_MS)
    }).catch(() => {
      if (controller.signal.aborted) return
      setFailed(true)
      timer = setTimeout(tick, POLL_MS * 3)
    })
    tick()
    return () => { controller.abort(); if (timer) clearTimeout(timer) }
  }, [base, key])
  if (!data) return failed
    ? <MatchingStatusTile status="Unavailable">Matching progress is not available right now. Trying again shortly.</MatchingStatusTile>
    : <SettingsTileSkeleton title="Matching" titleId="matching-status-heading" statusText="Checking…" subtitleText="Loading matching progress…" rows={2} />
  const total = (row: ProgressCounts) => row.done + waiting(row) + (row.failed ?? 0)
  if (!total(data.postings) && !(data.postings.skipped ?? 0) && !total(data.matches)) {
    return <MatchingStatusTile status="Up to date">No open postings to match yet. New jobs are scored as they are found.</MatchingStatusTile>
  }
  return <AnalysisProgressView data={data} />
}
