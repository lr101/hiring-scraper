import { useEffect, useRef, useState } from 'react'
import AnalysisProgress, { MatchingStatusTile } from './AnalysisProgress'
import { SettingsTileSkeleton } from './Skeleton'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const CACHE_KEY = 'radius-header-status-v1'
const CACHE_TTL_MS = 30_000

type Usage = {
  connected: boolean
  available: boolean
  provider?: string
  label?: string
  metered?: boolean
  used_percent: number | null
  resets_at: number | null
  long_used_percent: number | null
  long_resets_at: number | null
  long_window_minutes: number | null
}

type CachedSummary = {
  fetchedAt: number
  usage: Usage | null
  profileIds: number[]
}

function readCache(): CachedSummary | null {
  try {
    const raw = window.sessionStorage.getItem(CACHE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as CachedSummary
    if (Date.now() - parsed.fetchedAt > CACHE_TTL_MS) return null
    return parsed
  } catch {
    return null
  }
}

function writeCache(summary: CachedSummary) {
  try {
    window.sessionStorage.setItem(CACHE_KEY, JSON.stringify(summary))
  } catch {
  }
}

function resetLabel(seconds: number | null) {
  if (!seconds) return ''
  const minutes = Math.max(0, Math.round((seconds * 1000 - Date.now()) / 60000))
  if (minutes < 60) return `resets in ${minutes} min`
  const hours = Math.round(minutes / 60)
  return hours < 48 ? `resets in ${hours} h` : `resets in ${Math.round(hours / 24)} days`
}

function UsageMeter({ label, percent, resets }: { label: string; percent: number; resets: number | null }) {
  const level = percent >= 90 ? 'high' : percent >= 70 ? 'warn' : 'ok'
  return <div className="usage-meter">
    <div className="usage-meter-label">
      <span>{label}</span>
      <span><b>{Math.round(percent)}%</b> used{resets ? ` · ${resetLabel(resets)}` : ''}</span>
    </div>
    <div className={`usage-meter-bar usage-meter-${level}`} role="meter" aria-label={`${label} used`}
      aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(percent)}>
      <span style={{ width: `${Math.min(100, Math.max(0, percent))}%` }} />
    </div>
  </div>
}

export default function StatusPopover() {
  const cached = useRef<CachedSummary | null>(readCache())
  const [open, setOpen] = useState(false)
  const [usage, setUsage] = useState<Usage | null>(cached.current?.usage ?? null)
  const [profileIds, setProfileIds] = useState<number[] | null>(cached.current?.profileIds ?? null)
  const [usageFailed, setUsageFailed] = useState(false)
  const [profilesFailed, setProfilesFailed] = useState(false)
  const [matchingBusy, setMatchingBusy] = useState(false)
  const containerRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (cached.current && !open) return
    const controller = new AbortController()
    const { signal } = controller
    void Promise.allSettled([
      fetch(`${API}/api/v1/application-preparation/usage`, { cache: 'no-store', signal }).then(r => {
        if (!r.ok) throw new Error()
        return r.json() as Promise<Usage>
      }),
      fetch(`${API}/api/v1/profiles`, { cache: 'no-store', signal }).then(r => {
        if (!r.ok) throw new Error()
        return r.json() as Promise<{ items?: Array<{ id?: number }> }>
      }),
    ]).then(([usageRes, profilesRes]) => {
      if (signal.aborted) return
      let nextUsage = usage
      let nextIds = profileIds ?? []
      if (usageRes.status === 'fulfilled') {
        nextUsage = usageRes.value
        setUsage(usageRes.value)
        setUsageFailed(false)
      } else {
        setUsageFailed(true)
      }
      if (profilesRes.status === 'fulfilled') {
        nextIds = (profilesRes.value.items ?? [])
          .map(item => item.id)
          .filter((id): id is number => typeof id === 'number' && id >= 1)
        setProfileIds(nextIds)
        setProfilesFailed(false)
      } else {
        setProfilesFailed(true)
      }
      if (usageRes.status === 'fulfilled' || profilesRes.status === 'fulfilled') {
        const nextCache = { fetchedAt: Date.now(), usage: nextUsage, profileIds: nextIds }
        cached.current = nextCache
        writeCache(nextCache)
      }
    })
    return () => controller.abort()
  }, [open])

  useEffect(() => {
    if (!open) return
    const onPointer = (event: MouseEvent) => {
      if (!containerRef.current?.contains(event.target as Node)) setOpen(false)
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    document.addEventListener('mousedown', onPointer)
    document.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onPointer)
      document.removeEventListener('keydown', onKey)
    }
  }, [open])

  const pillTone = matchingBusy
    ? 'is-working'
    : usage?.connected
      ? (usage.used_percent != null && usage.used_percent >= 90 ? 'is-warn' : 'is-ok')
      : usage && !usage.connected
        ? 'is-muted'
        : 'is-ok'

  const pillText = matchingBusy
    ? 'Matching…'
    : usage?.connected && usage.available && usage.used_percent != null
      ? `${Math.round(usage.used_percent)}% quota`
      : usage?.connected
        ? 'Synced'
        : usage && !usage.connected
          ? 'Offline AI'
          : 'Status'

  const weekly = usage?.long_window_minutes
    ? usage.long_window_minutes >= 10080 ? 'This week' : 'Longer window'
    : null

  return <div className="header-status-wrap" ref={containerRef}>
    <button type="button" className={`header-status-pill ${pillTone}`}
      aria-expanded={open} aria-haspopup="dialog" aria-label={`System status: ${pillText}`}
      onClick={() => setOpen(current => !current)}>
      <span className="header-status-dot" aria-hidden="true" />
      <span className="header-status-label">{pillText}</span>
    </button>

    {open && <div className="header-status-popover" role="dialog" aria-label="Matching and subscription status">
      <div className="header-status-popover-head">
        <strong>System status</strong>
        <button type="button" className="text-button" onClick={() => setOpen(false)}>Close</button>
      </div>
      <div className="header-status-popover-body">
        {profileIds && profileIds.length > 0
          ? <AnalysisProgress base={API} profileIds={profileIds} onProgress={data => {
            const left = data.postings.queued + data.postings.retrying + (data.postings.awaiting_prerank ?? 0)
              + data.matches.queued + data.matches.retrying + (data.matches.awaiting_prerank ?? 0)
            setMatchingBusy(left > 0)
          }} />
          : profilesFailed
            ? <MatchingStatusTile status="Unavailable">Could not load profiles to check matching progress.</MatchingStatusTile>
            : profileIds
              ? <MatchingStatusTile status="No profile yet">Create your <a href="/profile" onClick={() => setOpen(false)}>profile</a> to start matching.</MatchingStatusTile>
              : <SettingsTileSkeleton title="Matching" titleId="header-matching-heading" statusText="Checking…" subtitleText="Loading matching progress…" rows={2} showLegend />}

        <section className="usage-tile" aria-labelledby="header-usage-heading">
          <div className="usage-tile-head">
            <h2 id="header-usage-heading">{usage?.provider || 'AI subscription'}</h2>
            <span>{usage?.connected ? 'Connected' : usage ? 'Not connected' : usageFailed ? 'Unavailable' : 'Checking…'}</span>
          </div>
          {usage?.connected && usage.available && usage.used_percent != null ? <>
            <UsageMeter label="Next 5 hours" percent={usage.used_percent} resets={usage.resets_at} />
            {weekly && usage.long_used_percent != null && <UsageMeter label={weekly} percent={usage.long_used_percent} resets={usage.long_resets_at} />}
          </> : <p className="usage-tile-empty">
            {usage && !usage.connected
              ? <>Connect {usage.label || 'an AI provider'} in <a href="/settings#ai" onClick={() => setOpen(false)}>Settings</a> to draft documents.</>
              : usage?.connected && usage.metered === false
                ? `${usage.label || 'This provider'} is connected. Check quota in your provider account.`
                : usageFailed ? 'Usage limits are not available right now.' : 'Reading subscription limits…'}
          </p>}
        </section>
      </div>
    </div>}
  </div>
}
