import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react'
import SiteHeader from './SiteHeader'
import { FeedRowsSkeleton, SkeletonPill } from './Skeleton'

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const apiUrl = (path: string) => `${API_BASE_URL}${path}`
const ATS_PROVIDERS = ['greenhouse', 'lever', 'personio', 'ashby', 'recruitee', 'smartrecruiters', 'workday', 'softgarden', 'successfactors', 'onlyfy']
const MANAGED_PROVIDERS = ['external_html', 'browser_html', 'rss', 'arbeitsagentur', ...ATS_PROVIDERS]

const JOB_BOARD_PROVIDERS = ['germantechjobs', 'arbeitnow']

type LocationFilter = {
  query: string; city: string; label: string; radius_km: number
  latitude: number | null; longitude: number | null; precision: string | null; country_code: string
}
type SourceConfig = { location_filter?: LocationFilter; terms?: string[]; uses_default_terms?: boolean; managed_adapter?: boolean }
type Feed = {
  id: number; company_id: number; company_name: string; company_website: string | null; company_career_url: string | null
  company_source: string
  provider: string; feed_url: string; board_url: string | null; source_config?: SourceConfig
  enabled: boolean; status: string; job_count: number | null; last_checked_at: string | null
  next_scan_at: string | null; last_error: string | null
}
type Company = { id: number; name: string; website_url: string | null }
type ManagedProvider = 'external_html' | 'browser_html' | 'rss' | 'arbeitsagentur' | 'ats'

function providerLabel(provider: string) {
  if (provider === 'browser_html') return 'JavaScript page · Chromium'
  if (provider === 'external_html') return 'Public HTML page'
  if (provider === 'html_jobs') return 'Company HTML page'
  if (provider === 'rss') return 'RSS / Atom feed'
  if (provider === 'germantechjobs') return 'GermanTechJobs job board'
  if (provider === 'arbeitnow') return 'Arbeitnow job board'
  if (provider === 'arbeitsagentur') return 'Agentur für Arbeit scheduled search'
  if (ATS_PROVIDERS.includes(provider)) {
    const label = provider.replaceAll('_', ' ')
    return `${label[0].toUpperCase()}${label.slice(1)} adapter`
  }
  return `${provider.replaceAll('_', ' ')} feed`
}

function isManagedProvider(provider: string) {
  return MANAGED_PROVIDERS.includes(provider)
}

function editorProvider(provider: string): ManagedProvider {
  return ATS_PROVIDERS.includes(provider) ? 'ats' : provider as ManagedProvider
}

function editorUrl(feed: Feed) {
  return ATS_PROVIDERS.includes(feed.provider) || feed.provider === 'arbeitsagentur'
    ? feed.board_url || feed.feed_url : feed.feed_url
}

function statusLabel(feed: Feed) {
  if (feed.status === 'source_replaced') return 'Replaced source'
  if (!feed.enabled) return 'Paused'
  const labels: Record<string, string> = {
    pending: 'Waiting to scan', parsed: 'Listings found', complete_empty: 'No listings found',
    windowed: 'Scanned · rolling feed', windowed_empty: 'No items in feed window',
    incomplete: 'Partly scanned', blocked: 'Access denied', bot_challenge: 'Bot or CAPTCHA challenge',
    throttled: 'Rate limited', schema_error: 'Could not read listings', browser_error: 'Browser could not render',
    unsupported: 'Browser runtime unavailable', failed: 'Could not scan', not_modified: 'Recently checked',
  }
  return labels[feed.status] ?? feed.status.replaceAll('_', ' ')
}

async function responseError(response: Response, fallback: string) {
  try {
    const payload = await response.json()
    return payload.detail || fallback
  } catch {
    return fallback
  }
}

function dateLabel(value: string | null) {
  if (!value) return 'Not checked yet'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'short' }).format(date)
}

function parseTerms(value: string) {
  return value.split(/[\n,]/).map(term => term.trim()).filter(Boolean)
}

function editorValues(items: Feed[]) {
  return {
    careerPages: Object.fromEntries(items.map(feed => [feed.id, feed.company_career_url ?? ''] as const)) as Record<number, string>,
    urls: Object.fromEntries(items.map(feed => [feed.id, editorUrl(feed)] as const)) as Record<number, string>,
    providers: Object.fromEntries(items.filter(feed => isManagedProvider(feed.provider))
      .map(feed => [feed.id, editorProvider(feed.provider)] as const)) as Record<number, ManagedProvider>,
    locations: Object.fromEntries(items.map(feed => [feed.id, feed.provider === 'arbeitsagentur' ? '' : feed.source_config?.location_filter?.query ?? ''] as const)) as Record<number, string>,
    radii: Object.fromEntries(items.map(feed => [feed.id, String(feed.provider === 'arbeitsagentur' ? 35 : feed.source_config?.location_filter?.radius_km ?? 35)] as const)) as Record<number, string>,
    terms: Object.fromEntries(items.map(feed => [feed.id, feed.source_config?.uses_default_terms
      ? '' : (feed.source_config?.terms ?? []).join('\n')] as const)) as Record<number, string>,
  }
}

export default function FeedSourcesPage() {
  const query = new URLSearchParams(window.location.search)
  const companyId = query.get('company_id') ?? ''
  const [feeds, setFeeds] = useState<Feed[]>([])
  const [feedTotal, setFeedTotal] = useState(0)
  const pageSize = 100
  const page = Math.min(1_000_000, Math.max(1, Number.parseInt(query.get('page') ?? '', 10) || 1))
  const offset = (page - 1) * pageSize
  const scope = companyId ? `company_id=${encodeURIComponent(companyId)}&` : ''
  const feedsUrl = apiUrl(`/api/v1/feeds?${scope}limit=${pageSize}&offset=${offset}`)
  const pageUrl = (number: number) => `/feeds?${scope}page=${number}`
  const [companyName, setCompanyName] = useState('')
  const [websiteUrl, setWebsiteUrl] = useState('')
  const [feedUrl, setFeedUrl] = useState('')
  const [provider, setProvider] = useState<ManagedProvider>('external_html')
  const [locationQuery, setLocationQuery] = useState('')
  const [radiusKm, setRadiusKm] = useState('35')
  const [terms, setTerms] = useState('')
  const [editedCareerPages, setEditedCareerPages] = useState<Record<number, string>>({})
  const [editedUrls, setEditedUrls] = useState<Record<number, string>>({})
  const [editedProviders, setEditedProviders] = useState<Record<number, ManagedProvider>>({})
  const [editedLocations, setEditedLocations] = useState<Record<number, string>>({})
  const [editedRadii, setEditedRadii] = useState<Record<number, string>>({})
  const [editedTerms, setEditedTerms] = useState<Record<number, string>>({})
  const [loading, setLoading] = useState(true)
  const [feedsLoaded, setFeedsLoaded] = useState(false)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [showAddForm, setShowAddForm] = useState(Boolean(companyId))
  const hasAutoOpenedAddRef = useRef(Boolean(companyId))
  const [editingFeedId, setEditingFeedId] = useState<number | null>(null)
  const dirtyFeedIdsRef = useRef<Set<number>>(new Set())
  const [busyFeedId, setBusyFeedId] = useState<number | null>(null)

  const markFeedDirty = (feedId: number) => { dirtyFeedIdsRef.current.add(feedId) }

  const syncEditorValues = useCallback((items: Feed[]) => {
    const values = editorValues(items)
    const merge = <T,>(current: Record<number, T>, incoming: Record<number, T>) => {
      const merged: Record<number, T> = { ...incoming }
      for (const dirtyId of dirtyFeedIdsRef.current) {
        if (dirtyId in current) merged[dirtyId] = current[dirtyId]
      }
      return merged
    }
    setEditedCareerPages(current => merge(current, values.careerPages))
    setEditedUrls(current => merge(current, values.urls))
    setEditedProviders(current => merge(current, values.providers))
    setEditedLocations(current => merge(current, values.locations))
    setEditedRadii(current => merge(current, values.radii))
    setEditedTerms(current => merge(current, values.terms))
  }, [])

  function resetFeedEditor(feed: Feed) {
    dirtyFeedIdsRef.current.delete(feed.id)
    const values = editorValues([feed])
    setEditedCareerPages(current => ({ ...current, ...values.careerPages }))
    setEditedUrls(current => ({ ...current, ...values.urls }))
    setEditedProviders(current => ({ ...current, ...values.providers }))
    setEditedLocations(current => ({ ...current, ...values.locations }))
    setEditedRadii(current => ({ ...current, ...values.radii }))
    setEditedTerms(current => ({ ...current, ...values.terms }))
  }

  const loadFeeds = useCallback(async (savedFeedId: number | null = null) => {
    const response = await fetch(feedsUrl)
    if (!response.ok) throw new Error(await responseError(response, 'Could not load job feeds.'))
    const payload = await response.json()
    if (savedFeedId !== null) dirtyFeedIdsRef.current.delete(savedFeedId)
    setFeeds(payload.items)
    setFeedTotal(payload.total ?? payload.items.length)
    setFeedsLoaded(true)
    syncEditorValues(payload.items)
  }, [syncEditorValues, feedsUrl])

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setFeedsLoaded(false)
    setFeeds([])
    setError('')
    Promise.all([
      fetch(feedsUrl).then(async response => {
        if (!response.ok) throw new Error(await responseError(response, 'Could not load job feeds.'))
        return response.json()
      }),
      companyId ? fetch(apiUrl(`/api/v1/companies/${companyId}`)).then(async response => {
        if (!response.ok) throw new Error(await responseError(response, 'Could not load this company.'))
        return response.json()
      }) : Promise.resolve(null),
    ]).then(([feedPayload, company]: [{ items: Feed[]; total?: number }, Company | null]) => {
      if (cancelled) return
      setFeeds(feedPayload.items)
      setFeedTotal(feedPayload.total ?? feedPayload.items.length)
      setFeedsLoaded(true)
      if (!hasAutoOpenedAddRef.current) {
        hasAutoOpenedAddRef.current = true
        const scoped = companyId ? feedPayload.items.filter(feed => String(feed.company_id) === companyId) : feedPayload.items
        if (page === 1 && scoped.length === 0) setShowAddForm(true)
      }
      const values = editorValues(feedPayload.items)
      setEditedCareerPages(values.careerPages)
      setEditedUrls(values.urls)
      setEditedProviders(values.providers)
      setEditedLocations(values.locations)
      setEditedRadii(values.radii)
      setEditedTerms(values.terms)
      if (company) {
        setCompanyName(company.name)
        setWebsiteUrl(company.website_url ?? '')
      }
    }).catch(reason => {
      if (!cancelled) setError(reason instanceof Error ? reason.message : 'Could not load job feeds.')
    }).finally(() => { if (!cancelled) setLoading(false) })
    return () => { cancelled = true }
  }, [companyId, feedsUrl, page])

  useEffect(() => {
    if (!feeds.some(feed => feed.enabled && feed.status === 'pending')) return
    const timer = window.setInterval(() => {
      void fetch(feedsUrl).then(async response => {
        if (!response.ok) throw new Error(await responseError(response, 'Could not refresh feed status.'))
        const payload = await response.json()
        setFeeds(payload.items)
        setFeedTotal(payload.total ?? payload.items.length)
      }).catch(reason => setError(reason instanceof Error ? reason.message : 'Could not refresh feed status.'))
    }, 4000)
    return () => window.clearInterval(timer)
  }, [feeds, feedsUrl])

  async function createFeed(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setSaving(true); setError(''); setNotice('')
    try {
      const trimmedLocation = locationQuery.trim()
      const response = await fetch(apiUrl('/api/v1/feeds'), {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          company_id: companyId ? Number(companyId) : undefined,
          company_name: companyName.trim() || undefined, website_url: websiteUrl || undefined,
          feed_url: feedUrl, provider,
          location_query: provider === 'arbeitsagentur' ? undefined : trimmedLocation || undefined,
          radius_km: provider === 'arbeitsagentur' || !trimmedLocation ? undefined : Number(radiusKm),
          terms: provider === 'arbeitsagentur' ? parseTerms(terms) : undefined,
        }),
      })
      if (!response.ok) throw new Error(await responseError(response, 'Could not add this page.'))
      await loadFeeds()
      setFeedUrl('')
      setNotice('Job source added. Its first scheduled scan is queued.')
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not add this page.')
    } finally { setSaving(false) }
  }

  async function updateFeed(feed: Feed, changes: Record<string, unknown>, resetEdited = false) {
    setError(''); setNotice('')
    const response = await fetch(apiUrl(`/api/v1/feeds/${feed.id}`), {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(changes),
    })
    if (!response.ok) throw new Error(await responseError(response, 'Could not update this feed.'))
    await loadFeeds(resetEdited ? feed.id : null)
  }

  const visibleFeeds = companyId ? feeds.filter(feed => String(feed.company_id) === companyId) : feeds

  async function scanNow(feed: Feed) {
    setError(''); setNotice('')
    const response = await fetch(apiUrl(`/api/v1/feeds/${feed.id}/scan`), { method: 'POST' })
    if (!response.ok) throw new Error(await responseError(response, 'Could not queue a scan.'))
    await loadFeeds()
    setNotice(`A scan for ${feed.company_name} is queued.`)
  }

  async function runAction(feedId: number, action: () => Promise<void>) {
    setBusyFeedId(feedId)
    try { await action() } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not update this feed.')
    } finally {
      setBusyFeedId(null)
    }
  }

  return <div className="app-shell">
    <SiteHeader active="settings" />
    <main id="main-content" className="content feed-sources-page">
      <div className="detail-top-bar">
        <a className="back-link" href="/settings#sources">← Back to Settings</a>
        {companyId && <a className="back-link" href={`/companies/${companyId}`}>← Back to {companyName || 'company'}</a>}
      </div>
      <section className="intro-row feed-page-heading">
        <div>
          <h1>Job feeds</h1>
          <p className="intro-copy">Connect public job pages, RSS feeds or supported adapters. Radius reads listings only and never submits applications.</p>
        </div>
        <button type="button" className="primary-small-button" onClick={() => setShowAddForm(current => !current)}>
          {showAddForm ? 'Hide form' : '+ Add source'}
        </button>
      </section>

      {error && <div className="error-banner" role="alert">{error}<button type="button" onClick={() => setError('')}>Dismiss</button></div>}
      {notice && <p className="feed-notice" role="status">{notice}</p>}

      {showAddForm && <section className="detail-panel feed-create-panel">
        <h2>Connect a job source</h2>
        <form className="feed-create-form" onSubmit={createFeed}>
          {companyId && <p className="feed-company-context">Adding a page for <strong>{companyName || 'this company'}</strong></p>}
          <label>{provider === 'ats' ? 'Company career page or ATS board URL' : 'Job listings URL'}
            <input required type="url" value={feedUrl} onChange={event => setFeedUrl(event.target.value)} placeholder={provider === 'arbeitsagentur' ? 'https://www.arbeitsagentur.de/jobsuche/' : provider === 'ats' ? 'https://careers.smartrecruiters.com/Company' : 'https://example.de/karriere/stellenangebote or an RSS feed URL'} />
          </label>
          <label>Page type
            <select value={provider} onChange={event => {
              const next = event.target.value as ManagedProvider
              setProvider(next)
              if (next === 'arbeitsagentur' && !feedUrl) setFeedUrl('https://www.arbeitsagentur.de/jobsuche/')
            }}>
              <option value="external_html">Public HTML page</option>
              <option value="browser_html">JavaScript page · Chromium</option>
              <option value="rss">RSS / Atom feed</option>
              <option value="ats">ATS career page · auto-detect</option>
              <option value="arbeitsagentur">Agentur für Arbeit · scheduled search</option>
            </select>
          </label>
          {!companyId && <label>Company or source name <span>(optional)</span>
            <input maxLength={500} value={companyName} onChange={event => setCompanyName(event.target.value)} placeholder="e.g. Company Careers or Job Board" />
          </label>}
          {!companyId && <label>Company website <span>(optional)</span>
            <input type="url" value={websiteUrl} onChange={event => setWebsiteUrl(event.target.value)} placeholder="https://example.de" />
          </label>}
          {provider !== 'arbeitsagentur' && <>
            <label>Limit listings to city <span>(optional)</span>
              <input maxLength={200} value={locationQuery} onChange={event => setLocationQuery(event.target.value)} placeholder="e.g. Karlsruhe" />
            </label>
            <label>Radius <span>(km)</span>
              <input type="number" min={1} max={200} step={1} value={radiusKm} onChange={event => setRadiusKm(event.target.value)} />
            </label>
          </>}
          {provider === 'arbeitsagentur' && <p className="feed-browser-note">Search area follows your scheduled discovery scans.</p>}
          {provider === 'arbeitsagentur' && <label className="regional-search-terms">Job terms <span>(optional; one per line or comma separated)</span>
            <textarea rows={3} maxLength={6000} value={terms} onChange={event => setTerms(event.target.value)} placeholder={'Softwareentwickler\nData Engineer'} />
          </label>}
          <div className="feed-form-submit">
            <button className="search-button feed-add-button" disabled={saving} type="submit">{saving ? 'Adding…' : 'Add source'} <span aria-hidden="true">→</span></button>
          </div>
        </form>
        <details className="info-disclosure">
          <summary>Supported adapters and scanning rules</summary>
          <p className="feed-browser-note">ATS auto-detect supports public Greenhouse, Lever, Personio, Ashby, Recruitee, SmartRecruiters, and Workday pages. The Agentur für Arbeit adapter follows each scheduled discovery area and runs with regular feed scans. If a source returns a bot or CAPTCHA challenge, its scheduled scan stops and records that reason.</p>
        </details>
      </section>}

      <section className="detail-panel feed-list-panel">
        <div className="feed-list-heading">
          <div>
            <h2>{companyId ? 'Company sources' : 'Saved sources'}</h2>
          </div>
          <div className="feed-list-heading-meta">
            <span className="section-count">{loading ? <SkeletonPill width={56} height={16} /> : `${feedTotal} ${feedTotal === 1 ? 'feed' : 'feeds'}`}</span>
            {page > 1 && <a className="page-link" href={pageUrl(page - 1)}>Previous</a>}
            {offset + pageSize < feedTotal && <a className="page-link" href={pageUrl(page + 1)}>Next</a>}
            {companyId && <a className="page-link" href="/feeds">All feeds</a>}
          </div>
        </div>
        {loading ? <FeedRowsSkeleton count={3} />
          : visibleFeeds.length ? <div className="managed-feed-list">{visibleFeeds.map(feed => {
            const isBaAdapter = feed.provider === 'arbeitsagentur' && (
              feed.source_config?.managed_adapter === true || feed.company_source === 'managed_feed' || Boolean(feed.source_config?.location_filter))
            const manuallyManaged = isManagedProvider(feed.provider) && (feed.provider !== 'arbeitsagentur' || isBaAdapter)
            const selectedProvider = editedProviders[feed.id] ?? editorProvider(feed.provider)
            const selectedTerms = selectedProvider === 'arbeitsagentur' ? parseTerms(editedTerms[feed.id] ?? '') : undefined
            const isEditing = editingFeedId === feed.id
            const isBusy = busyFeedId === feed.id
            return <article className={`managed-feed-row${isEditing ? ' is-editing' : ''}`} key={feed.id}>
              <div className="managed-feed-summary">
                <div className="managed-feed-info">
                  <div className="managed-feed-title-line">
                    <h3>{feed.company_name}</h3>
                    <span className={`feed-status-pill ${feed.enabled ? '' : 'is-paused'}`}>{statusLabel(feed)}</span>
                  </div>
                  <p className="managed-feed-subline">
                    {feed.provider === 'arbeitsagentur' && !isBaAdapter ? 'Agentur für Arbeit imported results' : providerLabel(feed.provider)}
                    {' · '}{feed.job_count ?? 0} {feed.job_count === 1 ? 'job' : 'jobs'}
                    {' · '}Last checked {dateLabel(feed.last_checked_at)}
                    {feed.provider !== 'arbeitsagentur' && feed.source_config?.location_filter
                      ? ` · ${feed.source_config.location_filter.query} (${feed.source_config.location_filter.radius_km} km)` : ''}
                    {isBaAdapter ? ' · Follows scheduled search areas' : ''}
                  </p>
                  {feed.last_error && feed.enabled && <p className="feed-last-error">{feed.last_error}</p>}
                </div>
                <div className="managed-feed-actions">
                  {(manuallyManaged || JOB_BOARD_PROVIDERS.includes(feed.provider)) && <button type="button" className="secondary-small-button" disabled={!feed.enabled || isBusy} onClick={() => void runAction(feed.id, () => scanNow(feed))}>{isBusy ? 'Working…' : 'Scan now'}</button>}
                  {(feed.provider !== 'arbeitsagentur' || isBaAdapter) && <button type="button" className="text-button" disabled={isBusy} onClick={() => void runAction(feed.id, () => updateFeed(feed, { enabled: !feed.enabled }))}>{feed.enabled ? 'Pause' : 'Resume'}</button>}
                  {!isEditing && <button type="button" className="text-button" aria-expanded={false} onClick={() => setEditingFeedId(feed.id)}>Edit</button>}
                </div>
              </div>
              {isEditing && <div className="managed-feed-editor">
                <label className="managed-feed-url">Career page URL
                  <input type="url" autoCapitalize="none" autoCorrect="off" spellCheck={false}
                    value={editedCareerPages[feed.id] ?? ''}
                    onChange={event => { markFeedDirty(feed.id); setEditedCareerPages(current => ({ ...current, [feed.id]: event.target.value })) }}
                    placeholder="https://company.de/karriere" />
                </label>
                {manuallyManaged ? <>
                  <label className="managed-feed-url">Listing URL
                    <input type="url" value={editedUrls[feed.id] ?? editorUrl(feed)} onChange={event => { markFeedDirty(feed.id); setEditedUrls(current => ({ ...current, [feed.id]: event.target.value })) }} />
                  </label>
                  <label className="managed-feed-url">Scraper type
                    <select value={selectedProvider} onChange={event => { markFeedDirty(feed.id); setEditedProviders(current => ({ ...current, [feed.id]: event.target.value as ManagedProvider })) }}>
                      <option value="external_html">Public HTML page</option>
                      <option value="browser_html">JavaScript page · Chromium</option>
                      <option value="rss">RSS / Atom feed</option>
                      <option value="ats">ATS career page · auto-detect</option>
                      <option value="arbeitsagentur">Agentur für Arbeit · scheduled search</option>
                    </select>
                  </label>
                  {selectedProvider !== 'arbeitsagentur' && <div className="managed-feed-location-row">
                    <label className="managed-feed-url">Limit listings to city <span>(optional)</span>
                      <input value={editedLocations[feed.id] ?? ''} onChange={event => { markFeedDirty(feed.id); setEditedLocations(current => ({ ...current, [feed.id]: event.target.value })) }} placeholder="e.g. Karlsruhe" />
                    </label>
                    <label className="managed-feed-url">Radius <span>(km)</span>
                      <input type="number" min={1} max={200} step={1} value={editedRadii[feed.id] ?? '35'} onChange={event => { markFeedDirty(feed.id); setEditedRadii(current => ({ ...current, [feed.id]: event.target.value })) }} />
                    </label>
                  </div>}
                  {selectedProvider === 'arbeitsagentur' && <label className="managed-feed-url regional-search-terms">Job terms <span>(optional)</span>
                    <textarea rows={2} value={editedTerms[feed.id] ?? ''} onChange={event => { markFeedDirty(feed.id); setEditedTerms(current => ({ ...current, [feed.id]: event.target.value })) }} placeholder="Built-in role list" />
                  </label>}
                </> : <p className="managed-feed-readonly">Source page: <a href={feed.board_url || feed.feed_url} target="_blank" rel="noreferrer">{feed.board_url || feed.feed_url} ↗</a></p>}
                <div className="managed-feed-editor-footer">
                  <button type="button" className="primary-small-button" disabled={isBusy} onClick={() => void runAction(feed.id, async () => {
                    await updateFeed(feed, manuallyManaged ? {
                      career_page_url: (editedCareerPages[feed.id] ?? '').trim() || null,
                      feed_url: editedUrls[feed.id] ?? editorUrl(feed),
                      provider: selectedProvider,
                      location_query: selectedProvider === 'arbeitsagentur' ? undefined : (editedLocations[feed.id] ?? '').trim() || null,
                      radius_km: selectedProvider === 'arbeitsagentur' ? undefined : (editedLocations[feed.id] ?? '').trim() ? Number(editedRadii[feed.id] ?? '35') : null,
                      terms: selectedTerms,
                    } : {
                      career_page_url: (editedCareerPages[feed.id] ?? '').trim() || null,
                    }, true)
                    setEditingFeedId(current => current === feed.id ? null : current)
                    setNotice(`Saved changes for ${feed.company_name}.`)
                  })}>{isBusy ? 'Saving…' : 'Save changes'}</button>
                  <button type="button" className="text-button" onClick={() => { resetFeedEditor(feed); setEditingFeedId(null) }}>Cancel</button>
                </div>
              </div>}
            </article>
          })}</div> : !feedsLoaded ? <div className="empty-state"><strong>Could not load job feeds</strong><p>Check your connection and try loading feeds again.</p><button type="button" className="secondary-small-button" onClick={() => { setError(''); void loadFeeds().catch(reason => setError(reason instanceof Error ? reason.message : 'Could not load job feeds.')) }}>Retry</button></div> : <div className="empty-state"><span className="empty-icon">↗</span><strong>{companyId ? 'No feeds for this company yet' : 'No job feeds yet'}</strong><p>Add a company careers page, public job board or RSS / Atom feed to start collecting listings.</p></div>}
      </section>
    </main>
  </div>
}
