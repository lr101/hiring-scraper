import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import SiteHeader from './SiteHeader'
import { elapsedLabel, hasWaitedTooLong } from './progress'
import { LocationCardsSkeleton, SkeletonBlock, SkeletonLine, SkeletonPill } from './Skeleton'

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const apiUrl = (path: string) => `${API_BASE_URL}${path}`

type ResolvedLocation = {
  search_scope?: 'radius' | 'state' | 'country'
  label: string; city?: string | null; state?: string | null; postcode?: string | null
  latitude: number; longitude: number; precision?: string; type?: string
}
type ConfiguredLocation = ResolvedLocation & {
  id: number; radius_km: number; interval_days: number; enabled: boolean; next_run_at: string | null
}
type DiscoveryJob = {
  search_scope?: 'radius' | 'state' | 'country'; state?: string | null; id: number; label: string; city: string | null; status: string; kind: string; stage: string
  radius_km: number; scheduled_for: string | null; created_at: string; started_at: string | null
  progress_message: string | null; progress_updated_at: string | null
  candidate_total: number; processed_count: number; succeeded_count: number
  failed_count: number; jobs_found: number; progress_percent: number
  companies_found: number; homepages_found: number; error?: string | null
}
type ActiveWorker = {
  id: string; kind: 'location_search' | 'company_crawl' | 'homepage_lookup' | 'job_feed_scan'; feed_id?: number
  title: string; activity: string; context: string | null; started_at: string | null
}
type GermanyMapProgress = {
  job_id: number; status: string; stage: string; complete: boolean; resumable: boolean; states_completed: number
  current_state_number: number | null; states_total: number; sections_saved: number
  companies_found: number; websites_found: number; scheduled_for: string | null; error: string | null
}
type RankedCompanyHealth = { total: number; daily: number; weekly: number; monthly: number; other: number; due: number; overdue: number; unscheduled: number }
type SpecialFeed = { id: number; company_name: string; company_source: string; provider: string; enabled: boolean; status: string; job_count: number | null; last_checked_at: string | null; next_scan_at: string | null; last_error: string | null; source_config?: { managed_adapter?: boolean; location_filter?: unknown } }

function runStatus(status: string) {
  const labels: Record<string, string> = {
    scheduled: 'Scheduled', queued: 'Waiting', running: 'In progress',
    completed: 'Finished', partial: 'Finished with some issues', failed: 'Could not finish',
    cancelled: 'Cancelled',
  }
  return labels[status] ?? 'In progress'
}

function runStep(stage: string) {
  return stage === 'company_homepage_discovery' ? 'Finding companies and websites'
    : stage === 'career_page_discovery' ? 'Checking company websites for jobs'
      : 'Finished'
}

function isActiveGermanyInventoryJob(job: DiscoveryJob) {
  return job.search_scope === 'country' && ['queued', 'running', 'scheduled'].includes(job.status)
    && ['company_homepage_discovery', 'career_page_discovery'].includes(job.stage)
}

function dateTime(value: string | null) {
  if (!value) return 'Not scheduled'
  // SQLite serializes UTC datetimes without an offset; interpret those as UTC.
  const withTimezone = /(?:Z|[+-]\d{2}:\d{2})$/i.test(value) ? value : `${value}Z`
  const date = new Date(withTimezone)
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat('en', {
    dateStyle: 'medium', timeStyle: 'short',
  }).format(date)
}

function rankedHealthSummary(health: RankedCompanyHealth) {
  const messages: string[] = []
  if (health.overdue) {
    messages.push(`${health.overdue} company ${health.overdue === 1 ? 'check is' : 'checks are'} more than 24 hours late`)
  }
  if (health.unscheduled) {
    messages.push(`${health.unscheduled} ${health.unscheduled === 1 ? 'company has' : 'companies have'} no next check scheduled`)
  }
  return messages.length ? `${messages.join('; ')}.` : 'All scheduled company checks are within their 24-hour grace period.'
}

function isGermanyBetweenSections(job: DiscoveryJob) {
  return job.search_scope === 'country' && job.stage === 'company_homepage_discovery'
    && job.status === 'scheduled' && Boolean(job.started_at) && !job.error
}

function germanySearchStatus(job: DiscoveryJob) {
  if (job.status === 'queued') return 'Search waiting to start'
  if (job.status === 'running') return 'Search working now'
  if (isGermanyBetweenSections(job)) return `Search continuing · next map section ${dateTime(job.scheduled_for)}`
  if (job.error) return `Map search issue · retry scheduled ${dateTime(job.scheduled_for)}`
  return `Search scheduled · ${dateTime(job.scheduled_for)}`
}

function germanySearchBadge(job: DiscoveryJob) {
  if (job.status === 'queued') return 'Queued'
  if (job.status === 'running' || isGermanyBetweenSections(job)) return 'Searching'
  if (job.error) return 'Retrying'
  return 'Scheduled'
}

function errorMessage(payload: { detail?: string }, fallback: string) {
  return payload.detail || fallback
}

export default function LocationsPage() {
  const [locations, setLocations] = useState<ConfiguredLocation[]>([])
  const [jobs, setJobs] = useState<DiscoveryJob[]>([])
  const [activeWorkers, setActiveWorkers] = useState<ActiveWorker[]>([])
  const [germanyMapProgress, setGermanyMapProgress] = useState<GermanyMapProgress | null>(null)
  const [rankedHealth, setRankedHealth] = useState<RankedCompanyHealth | null>(null)
  const [specialFeeds, setSpecialFeeds] = useState<SpecialFeed[]>([])
  const [query, setQuery] = useState('')
  const [searchScope, setSearchScope] = useState<'radius' | 'state' | 'country'>('country')
  const [states, setStates] = useState<string[]>([])
  const [selectedState, setSelectedState] = useState('Baden-Württemberg')
  const [radius, setRadius] = useState(15)
  const [intervalDays, setIntervalDays] = useState(7)
  const [choices, setChoices] = useState<ResolvedLocation[]>([])
  const [selectedIndex, setSelectedIndex] = useState(0)
  const [loading, setLoading] = useState(true)
  const [locationsLoaded, setLocationsLoaded] = useState(false)
  const [working, setWorking] = useState(false)
  const [resumingGermanyJobId, setResumingGermanyJobId] = useState<number | null>(null)
  const [cancellingJobId, setCancellingJobId] = useState<number | null>(null)
  const [workerActivityUnavailable, setWorkerActivityUnavailable] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [showAddForm, setShowAddForm] = useState(false)
  const hasAutoOpenedAddRef = useRef(false)

  useEffect(() => {
    const controller = new AbortController()
    fetch(apiUrl('/api/v1/states'), { signal: controller.signal }).then(async response => {
      if (!response.ok) throw new Error('Could not load German states.')
      setStates((await response.json()).items)
    }).catch(reason => { if (!controller.signal.aborted) setError(reason.message) })
    return () => controller.abort()
  }, [])

  const refresh = useCallback(async () => {
    const [locationResponse, jobResponse, workerResponse] = await Promise.all([
      fetch(apiUrl('/api/v1/locations')),
      fetch(apiUrl('/api/v1/discovery-jobs?limit=50')),
      fetch(apiUrl('/api/v1/active-workers')).catch(() => null),
    ])
    if (!locationResponse.ok || !jobResponse.ok) throw new Error('Could not load saved locations and search progress.')
    const [locationData, jobData] = await Promise.all([locationResponse.json(), jobResponse.json()])
    setLocations(locationData.items)
    setLocationsLoaded(true)
    if (!hasAutoOpenedAddRef.current) {
      hasAutoOpenedAddRef.current = true
      if (locationData.items.length === 0) setShowAddForm(true)
    }
    setJobs(jobData.items)
    try {
      if (!workerResponse?.ok) throw new Error('Could not load active worker status.')
      const workerData = await workerResponse.json()
      setActiveWorkers(workerData.items)
      setGermanyMapProgress(workerData.germany_map_progress ?? null)
      setWorkerActivityUnavailable(false)
    } catch {
      setActiveWorkers([])
      setGermanyMapProgress(null)
      setWorkerActivityUnavailable(true)
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const refreshRankedHealth = () => {
      fetch(apiUrl('/api/v1/ranked-company-health'), { signal: controller.signal })
        .then(async response => {
          if (!response.ok) return
          setRankedHealth(await response.json() as RankedCompanyHealth)
        })
        .catch(() => {})
    }
    refreshRankedHealth()
    const timer = window.setInterval(refreshRankedHealth, 60000)
    return () => { window.clearInterval(timer); controller.abort() }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const refreshSpecialFeeds = () => {
      fetch(apiUrl('/api/v1/feeds/special'), { signal: controller.signal })
        .then(async response => {
          if (!response.ok) return
          const feedData = await response.json()
          setSpecialFeeds(feedData.items as SpecialFeed[])
        })
        .catch(() => {})
    }
    refreshSpecialFeeds()
    const timer = window.setInterval(refreshSpecialFeeds, 30000)
    return () => { window.clearInterval(timer); controller.abort() }
  }, [])

  useEffect(() => {
    let cancelled = false
    refresh().catch(reason => { if (!cancelled) setError(reason instanceof Error ? reason.message : 'Could not load locations.') })
      .finally(() => { if (!cancelled) setLoading(false) })
    return () => { cancelled = true }
  }, [refresh])

  useEffect(() => {
    const timer = window.setInterval(() => {
      void refresh().catch(reason => setError(reason instanceof Error ? reason.message : 'Could not refresh search progress.'))
    }, 4000)
    return () => window.clearInterval(timer)
  }, [refresh])

  async function resolveLocation(event: FormEvent) {
    event.preventDefault()
    if (searchScope === 'country') {
      await saveLocation({ label: 'Germany', search_scope: 'country', latitude: 0, longitude: 0 })
      return
    }
    if (searchScope === 'state') {
      await saveLocation({ label: selectedState, state: selectedState, search_scope: 'state',
                           latitude: 0, longitude: 0 })
      return
    }
    if (query.trim().length < 2) return
    setWorking(true)
    setError('')
    setNotice('')
    try {
      const response = await fetch(apiUrl('/api/v1/locations/resolve'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ query: query.trim(), search_scope: 'radius' }),
      })
      const payload = await response.json()
      if (!response.ok) throw new Error(errorMessage(payload, 'Could not resolve that location.'))
      const results: ResolvedLocation[] = payload.results
      if (!results.length) throw new Error('No German city or postcode matched that search.')
      setChoices(results)
      setSelectedIndex(0)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not resolve that location.')
    } finally {
      setWorking(false)
    }
  }

  async function saveLocation(selected = choices[selectedIndex]) {
    if (!selected) return
    setWorking(true)
    setError('')
    setNotice('')
    try {
      const response = await fetch(apiUrl('/api/v1/locations'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...selected, radius_km: radius, interval_days: intervalDays }),
      })
      const payload = await response.json()
      if (!response.ok) throw new Error(errorMessage(payload, 'Could not save this location.'))
      setChoices([])
      setQuery('')
      setNotice(payload.already_saved
        ? `${payload.label} is already saved. Use “Search this place now” to refresh its company inventory.`
        : `${payload.label} was added. We’re finding ${payload.search_scope === 'country' ? 'companies across Germany' : payload.search_scope === 'state' ? 'companies across the whole state' : 'nearby companies'} and their websites now.`)
      await refresh()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not save this location.')
    } finally {
      setWorking(false)
    }
  }

  async function runNow(location: ConfiguredLocation) {
    setWorking(true)
    setError('')
    try {
      const response = await fetch(apiUrl('/api/v1/discovery-jobs'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ location_id: location.id }),
      })
      const payload = await response.json()
      if (!response.ok) throw new Error(errorMessage(payload, 'Could not start a search for this location.'))
      setNotice(`${payload.label}: ${runStatus(payload.status).toLowerCase()}.`)
      await refresh()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not start a search for this location.')
    } finally {
      setWorking(false)
    }
  }

  async function cancelSearch(job: DiscoveryJob) {
    setCancellingJobId(job.id)
    setError('')
    setNotice('')
    try {
      const response = await fetch(apiUrl(`/api/v1/discovery-jobs/${job.id}/cancel`), { method: 'POST' })
      if (!response.ok) throw new Error('Could not cancel this search. It may have already finished.')
      setNotice(`The search for ${job.label} was cancelled.`)
      await refresh()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not cancel this search.')
    } finally {
      setCancellingJobId(null)
    }
  }

  async function resumeGermanySearch(jobId: number) {
    setResumingGermanyJobId(jobId)
    setError('')
    setNotice('')
    try {
      const response = await fetch(apiUrl(`/api/v1/discovery-jobs/${jobId}/resume`), { method: 'POST' })
      const payload = await response.json()
      if (!response.ok) throw new Error(errorMessage(payload, 'Could not continue the Germany map search.'))
      setNotice('The Germany map search will continue from its last saved section.')
      await refresh()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not continue the Germany map search.')
    } finally {
      setResumingGermanyJobId(null)
    }
  }

  async function updateLocation(location: ConfiguredLocation, enabled: boolean) {
    setError('')
    try {
      const response = await fetch(apiUrl(`/api/v1/locations/${location.id}`), {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      })
      const payload = await response.json()
      if (!response.ok) throw new Error(errorMessage(payload, 'Could not update this schedule.'))
      await refresh()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not update this schedule.')
    }
  }

  async function deleteLocation(location: ConfiguredLocation) {
    if (!window.confirm(`Remove ${location.label} from your saved search areas?`)) return
    setError('')
    try {
      const response = await fetch(apiUrl(`/api/v1/locations/${location.id}`), { method: 'DELETE' })
      if (!response.ok) throw new Error('Could not remove this saved location.')
      setNotice(`${location.label} was removed from your saved locations.`)
      await refresh()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not remove this location schedule.')
    }
  }

  const currentJobs = jobs.filter(job => ['queued', 'running'].includes(job.status) || isGermanyBetweenSections(job))
  const scheduledJobs = jobs.filter(job => job.status === 'scheduled' && !isGermanyBetweenSections(job))
  const recentJobs = jobs.filter(job => ['completed', 'partial', 'failed', 'cancelled'].includes(job.status)).slice(0, 8)
  const germanyInventoryJob = jobs.find(isActiveGermanyInventoryJob)
  const comingUpLocations = locations.filter(location => location.enabled && location.search_scope !== 'country')
  const runningSpecialFeeds = specialFeeds.filter(feed => activeWorkers.some(worker => worker.kind === 'job_feed_scan' && worker.feed_id === feed.id))
  const upcomingSpecialFeeds = specialFeeds.filter(feed => !runningSpecialFeeds.includes(feed) && feed.next_scan_at)
  const unscheduledSpecialFeeds = specialFeeds.filter(feed => !runningSpecialFeeds.includes(feed) && !feed.next_scan_at)

  return <div className="app-shell">
    <SiteHeader active="settings" />
    <main id="main-content" className="content locations-page">
      <a className="back-link" href="/settings#sources">← Back to Settings</a>
      <section className="intro-row">
        <div>
          <h1>Search areas</h1>
          <p className="intro-copy">Places and schedules Radius uses to find employers and check their hiring pages.</p>
        </div>
        <button type="button" className="primary-small-button" onClick={() => setShowAddForm(current => !current)}>
          {showAddForm ? 'Hide form' : '+ Add area'}
        </button>
      </section>

      {error && <div className="error-banner" role="alert">{error}<button type="button" onClick={() => setError('')}>Dismiss</button></div>}
      {notice && <div className="notice-banner" role="status">{notice}<button type="button" onClick={() => setNotice('')}>Dismiss</button></div>}

      {showAddForm && <section className="location-setup-card">
        <div className="section-heading">
          <div><h2>Add a search area</h2></div>
          <p>Search all of Germany, a German state, or a local radius.</p>
        </div>
        <form className="location-setup-form" onSubmit={resolveLocation}>
          <label className="interval-control">
            <span className="control-label">Search coverage</span>
            <select aria-label="Search coverage" value={searchScope}
              onChange={event => { setSearchScope(event.target.value as 'radius' | 'state' | 'country'); setChoices([]) }}>
              <option value="country">All of Germany</option>
              <option value="radius">City or postcode with radius</option>
              <option value="state">Whole German state</option>
            </select>
          </label>
          {searchScope === 'country' ? <p className="location-setup-inline-note">All 16 states, checked section by section.</p> : searchScope === 'state' ? <label className="location-query-field">
            <span className="control-label">German state</span>
            <select aria-label="German state" value={selectedState} onChange={event => setSelectedState(event.target.value)}>
              {states.map(state => <option key={state} value={state}>{state}</option>)}
            </select>
          </label> : <label className="location-query-field">
            <span className="control-label">City or postcode</span>
            <input value={query} onChange={event => setQuery(event.target.value)} placeholder="e.g. Karlsruhe, Berlin, or 76133" />
          </label>}
          {searchScope === 'radius' && <label className="radius-control">
            <span className="control-label">Distance around it</span>
            <select value={radius} onChange={event => setRadius(Number(event.target.value))}>
              {[5, 10, 15, 25, 50, 100, 200].map(value => <option key={value} value={value}>{value} km</option>)}
            </select>
          </label>}
          {searchScope !== 'country' && <label className="interval-control">
            <span className="control-label">Check again</span>
            <select value={intervalDays} onChange={event => setIntervalDays(Number(event.target.value))}>
              {[1, 7, 14, 30, 60, 90].map(value => <option key={value} value={value}>{value === 1 ? 'Daily' : `Every ${value} days`}</option>)}
            </select>
          </label>}
          <button className="search-button" type="submit" disabled={working || (searchScope === 'radius' ? query.trim().length < 2 : searchScope === 'state' && !states.length)}>
            {working ? <span className="spinner small" /> : <span aria-hidden="true">⌕</span>}
            <span>{working ? 'Working…' : searchScope === 'country' ? 'Add Germany' : searchScope === 'state' ? 'Add state' : 'Find location'}</span>
          </button>
        </form>
        {choices.length > 0 && <div className="location-choice-panel">
          <label htmlFor="resolved-location">Select the matching German place</label>
          <select id="resolved-location" value={selectedIndex} onChange={event => setSelectedIndex(Number(event.target.value))}>
            {choices.map((choice, index) => <option value={index} key={`${choice.label}-${index}`}>{choice.label}</option>)}
          </select>
          <button className="secondary-button" type="button" disabled={working} onClick={() => void saveLocation()}>
            Add location and find companies
          </button>
        </div>}
        <details className="info-disclosure">
          <summary>How discovery cadence works</summary>
          <p className="location-setup-note">Germany discovery saves progress after each map section. Employers with at least 250 employees or recent job posts are checked daily; others are checked every 3, 7, or 30 days based on relevance. Local searches filter by work location; Germany and state searches include postings from employers discovered in that area.</p>
        </details>
      </section>}

      <section className="locations-list-section">
        <div className="section-heading">
          <div><h2>Saved search areas</h2></div>
          <span className="section-count">{loading ? <SkeletonPill width={56} height={16} /> : `${locations.length} ${locations.length === 1 ? 'place' : 'places'}`}</span>
        </div>
        {loading ? <LocationCardsSkeleton count={2} />
          : locations.length ? <div className="configured-locations-grid">
            {locations.map(location => <article className="configured-location-card" key={location.id}>
              <div className="configured-location-top">
                <span className="location-card-pin" aria-hidden="true">⌖</span>
                <span className={`schedule-state ${location.search_scope === 'country' || location.enabled ? 'is-enabled' : ''}`}>{location.search_scope === 'country' ? germanyInventoryJob ? germanySearchBadge(germanyInventoryJob) : 'Ranked' : location.enabled ? 'Repeats' : 'Paused'}</span>
              </div>
              <h3>{location.city || location.label.split(',')[0]}</h3>
              <p className="configured-location-label">{location.search_scope === 'country' ? 'All 16 states' : (location.state || location.postcode || location.label)}</p>
              <div className="location-card-meta"><span>{location.search_scope === 'country' ? 'All Germany' : location.search_scope === 'state' ? 'Whole state' : `Within ${location.radius_km} km`}</span><span>{location.search_scope === 'country' ? 'Continuous ranked checks' : `Every ${location.interval_days} days`}</span></div>
              <p className="next-run-label">{location.search_scope === 'country' ? 'Company page checks' : 'Next search'} <strong>{location.search_scope === 'country' ? 'Rank based' : location.enabled ? dateTime(location.next_run_at) : 'Paused'}</strong></p>
              {location.search_scope === 'country' && germanyInventoryJob && <p className="country-search-status" role="status"><span className="status-dot" />{germanySearchStatus(germanyInventoryJob)}</p>}
              <div className="location-card-actions">
                <a className="primary-small-button location-browse-button" href={location.search_scope === 'country' ? `/discover?view=jobs&country=DE&location_key=saved:${location.id}` : location.search_scope === 'state'
                  ? `/discover?view=jobs&state=${encodeURIComponent(location.state || location.label)}&location_key=saved:${location.id}`
                  : `/discover?view=jobs&lat=${location.latitude}&lon=${location.longitude}&radius_km=${location.radius_km}&place=${encodeURIComponent(location.city || location.label)}&location_key=saved:${location.id}`}>
                  View jobs →
                </a>
                <button type="button" className="secondary-small-button" disabled={working} onClick={() => void runNow(location)}>Search now</button>
                {location.search_scope !== 'country' && <button type="button" className="text-button" onClick={() => void updateLocation(location, !location.enabled)}>{location.enabled ? 'Pause' : 'Resume'}</button>}
                <button type="button" className="text-button text-danger" onClick={() => void deleteLocation(location)}>Remove</button>
              </div>
            </article>)}
          </div> : !locationsLoaded ? <div className="empty-panel"><strong>Could not load search areas</strong><span>Check your connection and retry.</span><button type="button" className="secondary-small-button" onClick={() => { setError(''); void refresh().catch(reason => setError(reason instanceof Error ? reason.message : 'Could not load locations.')) }}>Retry</button></div> : <div className="empty-panel"><strong>No saved locations yet</strong><span>Add a city, state or Germany above to find nearby companies.</span></div>}
      </section>

      <section className="worker-activity-section">
        <div className="section-heading">
          <div><h2>Active workers</h2></div>
          <span className="refresh-indicator">{!loading && !workerActivityUnavailable && <span className="status-dot" />} {loading ? 'Checking worker activity…' : workerActivityUnavailable ? 'Worker status unavailable' : `${activeWorkers.length} active · updates every few seconds`}</span>
        </div>
        {loading ? <div className="skeleton-stack" style={{ gap: 12 }} aria-busy="true">
          <SkeletonBlock height={110} radius={12} />
        </div> : <>
          {germanyMapProgress && <GermanyMapCoverage progress={germanyMapProgress} states={states}
            resuming={resumingGermanyJobId === germanyMapProgress.job_id}
            onResume={jobId => void resumeGermanySearch(jobId)} />}
          {workerActivityUnavailable ? <div className="empty-activity">Live worker status is temporarily unavailable.</div>
            : activeWorkers.length ? <div className="active-worker-grid">
            {activeWorkers.map(worker => <ActiveWorkerCard key={worker.id} worker={worker} />)}
          </div> : <div className="empty-activity">No discovery worker is running a task right now.</div>}
        </>}
      </section>

      <section className="crawl-activity-section">
        <div className="section-heading">
          <div><h2>Current and upcoming searches</h2></div>
          <span className="refresh-indicator">{!loading && <span className="status-dot" />} {loading ? 'Loading schedules…' : 'Updates every few seconds'}</span>
        </div>
        {loading ? <div className="activity-grid" aria-busy="true">
          <article className="activity-column skeleton-card"><SkeletonLine width={140} height={16} /><SkeletonBlock height={92} radius={10} /></article>
          <article className="activity-column skeleton-card"><SkeletonLine width={110} height={16} /><SkeletonBlock height={92} radius={10} /></article>
        </div> : <div className="activity-grid">
          <article className="activity-column">
            <div className="activity-column-heading"><h3>Current searches</h3><span>{currentJobs.length + runningSpecialFeeds.length}</span></div>
            {currentJobs.length ? currentJobs.map(job => <JobProgressCard key={job.id} job={job}
              cancellingJobId={cancellingJobId} onCancel={() => void cancelSearch(job)} />)
              : !runningSpecialFeeds.length && <div className="empty-activity">No searches are active. Start one from a saved location.</div>}
            {runningSpecialFeeds.map(feed => <SpecialFeedRow key={feed.id} feed={feed} running />)}
          </article>
          <article className="activity-column">
            <div className="activity-column-heading"><h3>Coming up</h3><span>{scheduledJobs.length + comingUpLocations.length + upcomingSpecialFeeds.length}</span></div>
            {scheduledJobs.map(job => <ScheduledJobCard key={`job-${job.id}`} job={job}
              cancellingJobId={cancellingJobId} onCancel={() => void cancelSearch(job)} />)}
            {comingUpLocations.map(location => <div className="scheduled-location" key={`location-${location.id}`}>
              <span className="scheduled-icon" aria-hidden="true">◷</span>
              <span><strong>{location.city || location.label}</strong><small>Repeats · {location.search_scope === 'country' ? 'all Germany' : location.search_scope === 'state' ? 'whole state' : `within ${location.radius_km} km`} · {location.search_scope === 'country' ? 'continuous ranked checks' : `every ${location.interval_days} days`}</small></span>
              <time>{dateTime(location.next_run_at)}</time>
            </div>)}
            {upcomingSpecialFeeds.map(feed => <SpecialFeedRow key={feed.id} feed={feed} />)}
            {unscheduledSpecialFeeds.length > 0 && <div className="unscheduled-feed-heading"><strong>Enabled feeds without a next scan</strong><span>{unscheduledSpecialFeeds.length}</span></div>}
            {unscheduledSpecialFeeds.map(feed => <SpecialFeedRow key={feed.id} feed={feed} />)}
            {!scheduledJobs.length && !comingUpLocations.length && !upcomingSpecialFeeds.length && !unscheduledSpecialFeeds.length && <div className="empty-activity">Nothing is scheduled.</div>}
          </article>
        </div>}
        {rankedHealth && <details className={`ranked-health ranked-health-disclosure ${rankedHealth.overdue || rankedHealth.unscheduled ? 'has-overdue' : ''}`} open={Boolean(rankedHealth.overdue || rankedHealth.unscheduled)}>
          <summary className="ranked-health-heading">
            <div><h3>Germany ranked checks</h3><p>{rankedHealthSummary(rankedHealth)}</p></div>
            <strong className={rankedHealth.overdue || rankedHealth.unscheduled ? 'health-late' : 'health-ok'}>{rankedHealth.overdue || rankedHealth.unscheduled ? 'Needs attention' : `On pace · ${rankedHealth.total.toLocaleString('en')} tracked`}</strong>
          </summary>
          <div className="ranked-health-metrics"><div><strong>{rankedHealth.total.toLocaleString('en')}</strong><span>companies tracked</span></div><div><strong>{rankedHealth.daily.toLocaleString('en')}</strong><span>daily</span></div><div><strong>{rankedHealth.weekly.toLocaleString('en')}</strong><span>weekly</span></div><div><strong>{rankedHealth.monthly.toLocaleString('en')}</strong><span>monthly</span></div><div><strong>{rankedHealth.other.toLocaleString('en')}</strong><span>other cadence</span></div><div><strong>{rankedHealth.due.toLocaleString('en')}</strong><span>due now</span></div><div className={rankedHealth.overdue ? 'health-late' : undefined}><strong>{rankedHealth.overdue.toLocaleString('en')}</strong><span>overdue &gt;24h</span></div><div><strong>{rankedHealth.unscheduled.toLocaleString('en')}</strong><span>no next check</span></div></div>
        </details>}
      </section>

      <section className="recent-crawls-section">
        <div className="section-heading"><div><h2>Recent results</h2></div></div>
        {loading ? <SkeletonBlock height={62} radius={10} /> : recentJobs.length ? <div className="recent-crawl-list">{recentJobs.map(job => <div className="recent-crawl-row" key={job.id}>
          <span><strong>{job.label}</strong><small>{runStep(job.stage)} · {dateTime(job.created_at)}</small></span>
          <span className={`history-status history-${job.status}`}>{runStatus(job.status)}</span>
          <span>{job.companies_found.toLocaleString('en')} companies · {job.homepages_found.toLocaleString('en')} websites</span>
          <span>{job.jobs_found.toLocaleString('en')} jobs found</span>
        </div>)}</div> : <div className="empty-activity">Finished searches will appear here.</div>}
      </section>
    </main>
  </div>
}

function SpecialFeedRow({ feed, running = false }: { feed: SpecialFeed; running?: boolean }) {
  const timing = running ? null : feed.next_scan_at
    ? `Next scan ${dateTime(feed.next_scan_at)}`
    : `No next scan scheduled · last checked ${dateTime(feed.last_checked_at)}`
  return <div className="scheduled-location special-feed-row">
    <span className="scheduled-icon" aria-hidden="true">✳</span>
    <span><strong>{feed.company_name || 'Agentur für Arbeit'}</strong><small>{running ? 'Scanning now' : feed.status.replaceAll('_', ' ')} · {feed.job_count ?? 0} listings{timing ? ` · ${timing}` : ''}{feed.last_error ? ` · Issue: ${feed.last_error}` : ''}</small></span>
    <a href="/feeds">Manage feed</a>
  </div>
}

function GermanyMapCoverage({ progress, states, resuming, onResume }: {
  progress: GermanyMapProgress; states: string[]; resuming: boolean; onResume: (jobId: number) => void
}) {
  const complete = progress.complete
  const currentStateNumber = progress.current_state_number ?? progress.states_total
  const currentState = states[currentStateNumber - 1] || `State ${currentStateNumber}`
  const mapping = progress.status === 'running' && progress.stage === 'company_homepage_discovery'
  const stopped = !complete && ['failed', 'partial', 'cancelled', 'completed'].includes(progress.status)
  const retrying = progress.status === 'scheduled' && Boolean(progress.error)
  const title = complete ? 'Map inventory complete'
    : mapping ? `Mapping ${currentState}`
      : stopped ? `Map stopped after ${progress.states_completed} states`
        : `Map saved through ${progress.states_completed} states`
  const statusLabel = complete ? 'Map saved'
    : mapping ? 'Mapping now'
      : retrying ? 'Retrying'
        : progress.status === 'scheduled' ? 'Next section scheduled'
          : progress.status === 'queued' ? 'Waiting to start'
            : stopped ? progress.status === 'failed' ? 'Map failed'
              : progress.status === 'cancelled' ? 'Cancelled' : 'Stopped'
              : 'Waiting to start'
  const detail = complete ? 'Germany’s map inventory is saved; ranked company website checks continue.'
    : mapping ? `State ${currentStateNumber} of ${progress.states_total} · each completed map section is saved before the next one runs.`
      : retrying ? `State ${currentStateNumber} is next · retry scheduled ${dateTime(progress.scheduled_for)}.`
        : progress.status === 'scheduled' ? `State ${currentStateNumber} is next · the saved map continues ${dateTime(progress.scheduled_for)}.`
          : stopped ? `The map search ${progress.status === 'cancelled' ? 'was cancelled' : progress.status === 'failed' ? 'failed' : 'stopped'} after saving ${progress.sections_saved} sections.`
            : 'The saved Germany map will continue when a worker is available.'
  return <article className="germany-map-coverage" aria-label="Germany map coverage">
    <div className="germany-map-coverage-heading">
      <div><span className="coverage-kicker">Germany map coverage</span><strong>{title}</strong></div>
      <span className="coverage-live"><span className="status-dot" />{statusLabel}</span>
    </div>
    <div className="coverage-metrics">
      <div><strong>{progress.states_completed}<span> / {progress.states_total}</span></strong><small>states completed</small></div>
      <div><strong>{progress.sections_saved.toLocaleString('en')}</strong><small>map sections saved</small></div>
      <div><strong>{progress.companies_found.toLocaleString('en')}</strong><small>companies mapped</small></div>
      <div><strong>{progress.websites_found.toLocaleString('en')}</strong><small>websites found</small></div>
    </div>
    <p>{detail}</p>
    {progress.resumable && <button type="button" className="primary-small-button coverage-resume-button"
      disabled={resuming} onClick={() => onResume(progress.job_id)}>{resuming ? 'Continuing…' : 'Continue from saved progress'}</button>}
  </article>
}

function ActiveWorkerCard({ worker }: { worker: ActiveWorker }) {
  const elapsed = elapsedLabel(worker.started_at)
  const labels: Record<ActiveWorker['kind'], string> = {
    location_search: 'Location search',
    company_crawl: 'Company discovery',
    homepage_lookup: 'Website lookup',
    job_feed_scan: 'Job feed scan',
  }
  return <article className="active-worker-card">
    <div className="active-worker-meta"><span>{labels[worker.kind]}</span>{elapsed && <time>Running {elapsed}</time>}</div>
    <h3>{worker.title}</h3>
    <p>{worker.activity}</p>
    {worker.context && <small>{worker.context}</small>}
  </article>
}

function JobProgressCard({ job, onCancel, cancellingJobId }: {
  job: DiscoveryJob; onCancel: () => void; cancellingJobId: number | null
}) {
  const waiting = job.status === 'queued'
  const germanyBetweenSections = isGermanyBetweenSections(job)
  const findingCompanies = job.stage === 'company_homepage_discovery' && job.status === 'running'
  const firstStepFailed = job.stage === 'company_homepage_discovery' && job.status === 'failed'
  const foundNoHomepages = job.stage === 'complete' && job.candidate_total === 0
  const elapsed = elapsedLabel(waiting ? job.created_at : job.progress_updated_at || job.started_at)
  const progressMessage = waiting
    ? `Waiting for the search service${elapsed ? ` · ${elapsed} elapsed` : ''}`
    : germanyBetweenSections
      ? `${job.progress_message || 'Germany search is between map sections'} · Next section ${dateTime(job.scheduled_for)}`
      : `${job.progress_message || (findingCompanies ? 'Searching nearby map listings' : runStep(job.stage))}${elapsed ? ` · ${elapsed} in this step` : ''}`
  const indeterminate = findingCompanies || waiting || germanyBetweenSections
  return <div className="job-progress-card">
    <div className="job-progress-top"><strong>{job.label}</strong><div className="job-progress-actions">
      <span className={`job-state ${germanyBetweenSections ? 'job-state-continuing' : `job-state-${job.status}`}`}>{germanyBetweenSections ? 'Continuing' : runStatus(job.status)}</span>
      <button type="button" className="cancel-search-button" disabled={cancellingJobId !== null}
        onClick={onCancel}>{cancellingJobId === job.id ? 'Cancelling…' : 'Cancel search'}</button>
    </div></div>
    <small>{runStep(job.stage)} · {job.search_scope === 'country' ? 'all Germany' : job.search_scope === 'state' ? 'whole state' : `within ${job.radius_km} km`}</small>
    <div className={`progress-track ${findingCompanies ? 'is-indeterminate' : ''} ${waiting || germanyBetweenSections ? 'is-waiting' : ''}`} role="progressbar" aria-label={runStep(job.stage)} aria-valuemin={0} aria-valuemax={100} {...(indeterminate ? { 'aria-valuetext': progressMessage } : { 'aria-valuenow': job.progress_percent })}>
      <span style={indeterminate ? undefined : { width: `${job.progress_percent}%` }} />
    </div>
    <div className="progress-caption">{indeterminate
      ? <span>{progressMessage}</span>
      : firstStepFailed ? <span>The company and website search could not be completed.</span>
        : foundNoHomepages ? <span>Company and website search finished.</span>
          : <><span>{progressMessage}</span><strong>{job.processed_count} of {job.candidate_total} checked · {job.progress_percent}%</strong></>}</div>
    {waiting && hasWaitedTooLong(job.created_at) && <p className="progress-wait-note">This search has not started yet. It will begin when the search service is available.</p>}
    {germanyBetweenSections && <p className="progress-wait-note">The Germany search will continue automatically at the scheduled time.</p>}
    <div className="progress-results"><span>{job.companies_found} companies found</span><span>{job.homepages_found} websites found</span><span>{job.jobs_found} jobs found</span></div>
    {job.search_scope === 'country' && <a className="job-results-link" href="/discover?country=DE&amp;view=jobs">Browse Germany job results</a>}
    {job.error && <p className="job-error">We couldn’t finish this search. Try again later.</p>}
  </div>
}

function ScheduledJobCard({ job, onCancel, cancellingJobId }: {
  job: DiscoveryJob; onCancel: () => void; cancellingJobId: number | null
}) {
  const retryingGermany = job.search_scope === 'country' && Boolean(job.error)
  return <div className="scheduled-location">
    <span className="scheduled-icon" aria-hidden="true">◷</span>
    <span><strong>{job.label}</strong><small>{retryingGermany ? 'Retry scheduled after a temporary map search issue · all Germany' : `One-time search · ${job.search_scope === 'country' ? 'all Germany' : job.search_scope === 'state' ? 'whole state' : `within ${job.radius_km} km`}`}</small></span>
    <time>{dateTime(job.scheduled_for)}</time>
    <button type="button" className="cancel-search-button" disabled={cancellingJobId !== null}
      onClick={onCancel}>{cancellingJobId === job.id ? 'Cancelling…' : 'Cancel search'}</button>
  </div>
}
