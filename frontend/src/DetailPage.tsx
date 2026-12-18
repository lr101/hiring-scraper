import JobPage, { type Job } from './JobPage'
import { useEffect, useState, type FormEvent } from 'react'
import SiteHeader from './SiteHeader'
import ApplicationSwipeCard, { ApplicationStateBadge } from './ApplicationSwipeCard'
import { applicationStatusLabel, saveApplication, trackJobInteraction } from './applications'
import type { Application, ApplicationSwipeAction } from './applications'
import JobOverviewTags from './JobOverviewTags'
import type { Profile } from './profile'
import { DetailPageSkeleton, SkeletonPill } from './Skeleton'
import { parseAutoApplyOrigin } from './autoApply/workspaceModel'
import { goBackOrNavigate } from './router'
import { loadJourneyView } from './journeyView'
import { fetchCached, getJson, readCache, writeCache } from './apiCache'

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const apiUrl = (path: string) => `${API_BASE_URL}${path}`

type Feed = { id: number; provider: string; board_url: string | null; feed_url: string; status: string; enabled?: boolean; job_count: number | null; last_checked_at: string | null }
type Company = {
  crawl_paused: boolean; crawl_interval_days: number | null; crawl_reason: string | null; next_check_at: string | null; employee_count: number | null
  id: number; name: string; category: string | null; website_url: string | null; domain: string | null
  domain_evidence_url: string | null; career_url: string | null; career_status: string
  latitude: number | null; longitude: number | null; location_precision: string | null
  location_label: string | null; source_url: string | null; active_job_count: number
  feeds: Feed[]; jobs: Job[]
}

function ExternalLink({ href, children, onClick }: { href: string; children: React.ReactNode; onClick?: () => void }) {
  return <a className="page-link" href={href} target="_blank" rel="noreferrer" onClick={onClick}>{children}<span aria-hidden="true">↗</span></a>
}

export default function DetailPage({ kind, id }: { kind: 'company' | 'job'; id: number }) {
  const [record, setRecord] = useState<Company | Job | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [profileId, setProfileId] = useState(() => new URLSearchParams(window.location.search).get('profile_id') ?? '')
  const [profiles, setProfiles] = useState<Profile[]>([])
  const [profilesReady, setProfilesReady] = useState(false)
  const [profileSelectionRequired, setProfileSelectionRequired] = useState(false)
  const [profileError, setProfileError] = useState('')
  const [trackingError, setTrackingError] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    const profilesUrl = apiUrl('/api/v1/profiles')
    const cachedProfiles = readCache<{ items: Profile[] }>(profilesUrl)?.data
    const profilesRequest = cachedProfiles ? Promise.resolve(cachedProfiles)
      : fetchCached(profilesUrl, () => getJson<{ items: Profile[] }>(profilesUrl), { persist: true })
    profilesRequest.then(data => {
      if (controller.signal.aborted) return
      const requested = new URLSearchParams(window.location.search).get('profile_id')
      setProfiles(data.items)
      if (requested) {
        const selected = data.items.find((profile: Profile) => String(profile.id) === requested)
        if (selected) {
          setProfileId(String(selected.id))
        } else {
          setProfileId('')
          setProfileSelectionRequired(data.items.length > 0)
          setProfileError(data.items.length > 0
            ? 'The selected application profile is unavailable. Choose a profile to continue.'
            : 'The selected application profile is unavailable. Details will be shown without application tracking.')
          if (data.items.length > 0) setLoading(false)
        }
      } else {
        const selected = data.items[0]
        setProfileId(selected ? String(selected.id) : '')
      }
      setProfilesReady(true)
    }).catch(reason => { if (!controller.signal.aborted) { setProfileError(reason.message); setProfilesReady(true) } })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    if (profileSelectionRequired) return
    const controller = new AbortController()
    let cancelled = false
    setLoading(current => record ? current : true)
    setError('')
    setTrackingError('')
    const boardParams = new URLSearchParams(window.location.search)
    const detailParams = new URLSearchParams()
    if (kind === 'job') {
      for (const [from, to] of [['lat','latitude'],['lon','longitude'],['radius_km','radius_km'],['place','place'],['country_code','country_code'],['state','state'],['country','country']]) {
        const value = boardParams.get(from)
        if (value) detailParams.set(to, value)
      }
    }
    if (profileId) detailParams.set('profile_id', profileId)
    const url = apiUrl(`/api/v1/${kind === 'company' ? 'companies' : 'jobs'}/${id}${detailParams.size ? `?${detailParams}` : ''}`)
    const cached = readCache<Company | Job>(url)?.data
    if (cached) {
      setRecord(cached)
      setLoading(false)
    }
    fetchCached(url, () => getJson<Company | Job>(url))
      .then(payload => {
        if (cancelled) return
        setRecord(payload)
        setLoading(false)
        if (kind === 'job' && profileId && !(payload as Job).application) {
          void trackJobInteraction(API_BASE_URL, Number(profileId), id, (payload as Job).application, 'view')
            .then(application => {
              if (!application) return
              writeCache(url, { ...(payload as Job), application })
              if (!cancelled) setRecord(current => current ? { ...current, application } : current)
            })
            .catch(() => {
              if (!cancelled) setTrackingError('This role could not be added to your applications yet. You can still set its stage below.')
            })
        }
      })
      .catch(reason => {
        if (!cancelled && !controller.signal.aborted && !cached) {
          setError(reason instanceof Error ? reason.message : 'Could not load this record.')
          setLoading(false)
        }
      })
    return () => { cancelled = true; controller.abort() }
  }, [id, kind, profileId, profileSelectionRequired])

  useEffect(() => {
    if (!profilesReady || profileSelectionRequired) return
    const url = new URL(window.location.href)
    if (profileId) url.searchParams.set('profile_id', profileId)
    else url.searchParams.delete('profile_id')
    window.history.replaceState(window.history.state, '', url)
  }, [profileId, profileSelectionRequired, profilesReady])

  const searchParams = new URLSearchParams(window.location.search)
  const autoApplyOrigin = kind === 'job'
    ? parseAutoApplyOrigin(window.location.search)
    : { fromAutoApply: false, viaJob: false, returnHref: '/auto-apply', returnHash: null }
  const fromApplications = kind === 'job' && searchParams.get('from') === 'applications'
  const applicationReturnQuery = new URLSearchParams()
  if (searchParams.has('profile_ids')) applicationReturnQuery.set('profile_ids', searchParams.get('profile_ids') ?? '')
  else if (profileId) applicationReturnQuery.set('profile_id', profileId)
  const returnStatus = searchParams.get('status')
  if (searchParams.has('statuses')) applicationReturnQuery.set('statuses', searchParams.get('statuses') ?? '')
  else if (returnStatus) applicationReturnQuery.set('status', returnStatus)
  // Return to the exact Journey view you left (tab, search, page, open row) when this tab has one.
  const applicationsBackHref = loadJourneyView()?.href
    ?? `/applications${applicationReturnQuery.size ? `?${applicationReturnQuery}` : ''}`

  const discoverBackHref = (() => {
    const p = new URLSearchParams(window.location.search)
    if (kind === 'job' && !p.has('view')) p.set('view', 'jobs')
    return `/discover${p.size ? `?${p}` : ''}`
  })()

  const backHref = autoApplyOrigin.fromAutoApply
    ? autoApplyOrigin.returnHref
    : fromApplications
      ? applicationsBackHref
      : discoverBackHref
  const backLabel = autoApplyOrigin.fromAutoApply
    ? 'Back to Auto-apply'
    : fromApplications
      ? 'Back to Journey'
      : 'Back to Explore'
  const activeNav = autoApplyOrigin.fromAutoApply
    ? 'auto-apply'
    : fromApplications
      ? 'applications'
      : 'directory'

  return <div className="app-shell">
    <SiteHeader active={activeNav} />
    <main id="main-content" className="content detail-page">
      <div className="detail-top-bar">
        <a
          className="back-link"
          href={backHref}
          onClick={event => {
            if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
            event.preventDefault()
            goBackOrNavigate(backHref)
          }}
        >
          ← {backLabel}
        </a>
        {!profilesReady ? <div className="detail-profile-context" aria-hidden="true">
          <span>Profile</span>
          <SkeletonPill width={116} height={24} />
        </div> : (profiles.length > 1 || profileSelectionRequired) && <div className="detail-profile-context">
          <span>Profile</span>
          <select aria-label="Application profile" value={profileId}
            onChange={event => {
              setProfileId(event.target.value)
              setProfileSelectionRequired(false)
              setProfileError('')
            }}>
            {profileSelectionRequired && <option value="">Choose a profile</option>}
            {profiles.map(profile => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
          </select>
        </div>}
      </div>
      {profileError && <div className="error-banner" role="alert">{profileError}</div>}
      {trackingError && <p className="tracking-error-note" role="status">{trackingError}</p>}
      {loading ? <DetailPageSkeleton kind={kind} />
          : error ? <div className="error-banner" role="alert">{error}<a href={autoApplyOrigin.fromAutoApply ? autoApplyOrigin.returnHref : '/discover'}>{autoApplyOrigin.fromAutoApply ? 'Return to Auto-apply' : 'Return to Explore'}</a></div>
          : kind === 'company' && record ? <CompanyPage company={record as Company} profileId={profileId ? Number(profileId) : null}
              onApplicationSaved={(jobId, application) => setRecord(current => current && 'jobs' in current
                ? { ...current, jobs: current.jobs.map(job => job.id === jobId ? { ...job, application } : job) } : current)} />
            : record ? <JobPage job={record as Job} profileId={profileId ? Number(profileId) : null}
              onApplicationSaved={application => setRecord(current => {
                if (!current) return current
                const next = { ...current, application } as Job
                writeCache(apiUrl(`/api/v1/jobs/${id}${profileId ? `?profile_id=${profileId}` : ''}`), next)
                return next
              })}
              onEmailUpdated={async () => {
                const detailUrl = apiUrl(`/api/v1/jobs/${id}${profileId ? `?profile_id=${profileId}` : ''}`)
                try {
                  const fresh = await getJson<Job>(detailUrl)
                  writeCache(detailUrl, fresh)
                  setRecord(fresh)
                } catch {
                  // Keep current view if refresh fails.
                }
              }} /> : null}
    </main>
  </div>
}

function CompanyPage({ company, profileId, onApplicationSaved }: {
  company: Company
  profileId: number | null
  onApplicationSaved: (jobId: number, application: Application) => void
}) {
  const [companyDomain, setCompanyDomain] = useState(company.domain ?? '')
  const [editingDomain, setEditingDomain] = useState(false)
  const [domainSaving, setDomainSaving] = useState(false)
  const [domainError, setDomainError] = useState('')
  const [domainNotice, setDomainNotice] = useState('')
  const [savingJobId, setSavingJobId] = useState<number | null>(null)
  const [applicationError, setApplicationError] = useState('')
  const [applicationNotice, setApplicationNotice] = useState('')
  const openJobs = company.jobs.filter(job => job.is_active !== false)
  const closedJobsCount = company.jobs.length - openJobs.length
  const nextCheckFormatted = company.crawl_paused
    ? 'Paused until fresh evidence or a manual search'
    : company.next_check_at
      ? new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(company.next_check_at))
      : 'Pending'
  const statusLabels: Record<string, string> = {
    jobs_feed_found: 'Job listings found', career_page_found: 'Hiring page found',
    jobs_extracted: 'Jobs found on company website', unresolved: 'Hiring page not found yet',
    not_checked: 'Not checked yet', provider_detected: 'Hiring page found',
  }
  const precisionLabels: Record<string, string> = {
    point: 'Map point', feature_center: 'Area center', city_centroid: 'City center',
    address: 'Street address', place_point: 'Place marker',
  }
  const providerLabels: Record<string, string> = {
    greenhouse: 'Company hiring page', lever: 'Company hiring page', personio: 'Company hiring page', ashby: 'Company hiring page',
    schema_org: 'Company job page', html_jobs: 'Company job page', external_html: 'Public job page',
    browser_html: 'JavaScript job page', rss: 'RSS / Atom job feed',
    arbeitsagentur: 'Bundesagentur für Arbeit job listing',
  }
  const feedStatusLabels: Record<string, string> = {
    parsed: 'checked', complete_empty: 'checked · no jobs', incomplete: 'partly checked',
    windowed: 'scanned · rolling feed', windowed_empty: 'checked · no items in feed window',
    blocked: 'site access blocked', bot_challenge: 'bot challenge', paused: 'paused',
    throttled: 'try again later', schema_error: 'could not read listings',
    failed: 'could not check', not_modified: 'checked recently', unsupported: 'not supported yet',
  }

  async function updateJobApplication(job: Job, action: ApplicationSwipeAction) {
    if (profileId === null || savingJobId !== null) return
    setSavingJobId(job.id)
    setApplicationError('')
    setApplicationNotice('')
    try {
      const application = await saveApplication(API_BASE_URL, profileId, job.id, action.status, action.kind)
      onApplicationSaved(job.id, application)
      const stage = applicationStatusLabel(application.status)
      setApplicationNotice(action.kind === 'undo' ? `${job.title} restored to ${stage}.` : `${job.title} moved to ${stage}.`)
    } catch (reason) {
      setApplicationError(reason instanceof Error ? reason.message : 'Could not update this application stage.')
    } finally {
      setSavingJobId(null)
    }
  }

  async function saveCompanyDomain(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setDomainSaving(true)
    setDomainError('')
    setDomainNotice('')
    try {
      const response = await fetch(apiUrl(`/api/v1/companies/${company.id}`), {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ domain: companyDomain.trim() || null }),
      })
      const payload = await response.json().catch(() => ({}))
      if (!response.ok) throw new Error(payload.detail ?? 'Could not save the company domain.')
      setCompanyDomain(payload.domain ?? '')
      setEditingDomain(false)
      setDomainNotice('Company domain saved.')
    } catch (reason) {
      setDomainError(reason instanceof Error ? reason.message : 'Could not save the company domain.')
    } finally {
      setDomainSaving(false)
    }
  }

  return <>
    <section className="detail-hero">
      <p className="eyebrow">Company · {company.category?.replaceAll('_', ' ') || 'business'}</p>
      <h1>{company.name}</h1>
      <p className="intro-copy">{[company.location_label, statusLabels[company.career_status]].filter(Boolean).join(' · ') || 'Open roles, hiring page and discovery status.'}</p>
      <div className="detail-links">
        {company.career_url && <a className="primary-button" href={company.career_url} target="_blank" rel="noreferrer">Hiring page <span aria-hidden="true">↗</span></a>}
        {company.website_url && <ExternalLink href={company.website_url}>Company website</ExternalLink>}
        {company.domain_evidence_url && <a className="detail-subtle-link" href={company.domain_evidence_url} target="_blank" rel="noreferrer">Website listing ↗</a>}
        {company.source_url && <a className="detail-subtle-link" href={company.source_url} target="_blank" rel="noreferrer">OpenStreetMap ↗</a>}
      </div>
    </section>
    <section className="detail-layout">
      <article className="detail-panel company-jobs-panel">
        <p className="eyebrow">Open jobs</p>
        <h2>{openJobs.length} {openJobs.length === 1 ? 'role' : 'roles'}{closedJobsCount > 0 ? <small className="panel-count-note"> · {closedJobsCount} closed</small> : null}</h2>
        {applicationError && <p className="error-banner" role="alert">{applicationError}</p>}
        {applicationNotice && <p className="evidence-note" role="status">{applicationNotice}</p>}
        {openJobs.length ? openJobs.map(job => {
          const jobParams = new URLSearchParams(window.location.search)
          if (profileId) jobParams.set('profile_id', String(profileId))
          const href = `/jobs/${job.id}${jobParams.size ? `?${jobParams}` : ''}`
          return <ApplicationSwipeCard key={job.id} application={job.application} disabled={profileId === null || savingJobId !== null}
            className={`job-result-card company-job-card status-${job.application?.status ?? 'untracked'}`}
            onAction={action => { void updateJobApplication(job, action) }}>
            <div className="company-job-top">
              <a className="company-job-link" href={href}>
                <span><strong>{job.title}</strong><small>{job.location_text || 'Work location not listed'} · {providerLabels[job.provider] || 'Company job page'}</small></span>
              </a>
              <ApplicationStateBadge application={job.application} />
            </div>
            <JobOverviewTags job={job} />
          </ApplicationSwipeCard>
        }) : <p className="muted">No open jobs were found on this company’s website yet.</p>}
      </article>
      <article className="detail-panel">
        <p className="eyebrow">Hiring status & sources</p>
        <h2>{statusLabels[company.career_status] || 'Not checked yet'}</h2>
        <div className="metadata-grid">
          <div className="meta-item company-domain-meta">
            <div className="company-domain-head">
              <span>Company domain</span>
              {!editingDomain && <button type="button" className="text-button" onClick={() => { setEditingDomain(true); setDomainNotice(''); setDomainError('') }}>Edit</button>}
            </div>
            {editingDomain ? <form className="company-domain-editor" onSubmit={saveCompanyDomain}>
              <div className="company-domain-input">
                <input id="company-domain" aria-label="Company domain" type="text" maxLength={255} autoCapitalize="none" autoCorrect="off"
                  spellCheck={false} value={companyDomain} onChange={event => setCompanyDomain(event.target.value)}
                  placeholder="e.g. company.de" />
                <button className="primary-small-button" type="submit" disabled={domainSaving}>{domainSaving ? 'Saving…' : 'Save'}</button>
                <button className="text-button" type="button" onClick={() => { setCompanyDomain(company.domain ?? ''); setEditingDomain(false); setDomainError('') }}>Cancel</button>
              </div>
            </form> : <strong>{companyDomain || 'Not set'}</strong>}
            {domainError && <small className="company-domain-error" role="alert">{domainError}</small>}
            {domainNotice && <small className="company-domain-notice" role="status">{domainNotice}</small>}
          </div>
          <Meta label="Business type" value={(company.category || company.location_label)?.replaceAll('_', ' ') || 'Not listed'} />
          <Meta label="Location detail" value={precisionLabels[company.location_precision || ''] || company.location_precision || 'Not provided'} />
          <Meta label="Check schedule" value={company.crawl_paused ? 'Paused' : company.crawl_interval_days === 1 ? 'Daily' : `Every ${company.crawl_interval_days ?? 7} days`} />
          <Meta label="Why this schedule" value={company.crawl_reason || 'Waiting for employer evidence'} />
          <Meta label="Next check" value={nextCheckFormatted} />
          <Meta label="Indexed active listings" value={String(company.active_job_count ?? openJobs.length)} />
        </div>
        <div className="feed-section-heading"><h3 className="panel-subheading">Job listing sources</h3>
          <a className="settings-inline-link" href={`/feeds?company_id=${company.id}`}>Manage feeds →</a></div>
        {company.feeds.length ? company.feeds.map(feed => <div className="feed-record" key={feed.id}>
          <div><strong>{providerLabels[feed.provider] || 'Company job page'}</strong><span>{feed.job_count ?? 0} listings · {feedStatusLabels[feed.status] || 'needs checking'}</span></div>
          <ExternalLink href={feed.board_url || feed.feed_url}>View listings</ExternalLink>
        </div>) : <p className="muted">No job listings found on this company’s website yet.</p>}
      </article>
    </section>
  </>
}

function Meta({ label, value, wide = false }: { label: string; value?: string | null; wide?: boolean }) {
  const displayValue = value?.trim()
  if (!displayValue || /^(?:not listed|not found|not provided|not specified|unknown|n\/a|none)$/i.test(displayValue)) return null
  return <div className={`meta-item${wide ? ' meta-item-wide' : ''}`}><span>{label}</span><strong>{displayValue}</strong></div>

}
