import { useEffect, useState, type ReactNode } from 'react'
import JobEvidence, { JobPostingAnalysis, languageRequirementLabel } from './JobEvidence'
import type { AnalysisState, Enrichment, PostingAnalysis, ProfileMatch } from './JobEvidence'
import { FitChecklists, fitCounts } from './ScoreBreakdown'
import { JobDescription, type DescriptionBlock } from './JobDescription'
import { trackJobInteraction } from './applications'
import type { Application } from './applications'
import StageSelect, { StageNote } from './StageSelect'
import DocumentsPanel from './DocumentsPanel'
import JourneyEmails from './JourneyEmails'
import { autoApplyLabel, relativeDate } from './journeyModel'
import type { DocumentStatus, EmployerHistory, JourneyEmail, StageReason } from './journeyModel'
import type { CityElectionResult } from './profile'
import { buildJobApplyHref } from './navigation'
import { hasReadyDocuments, recommendedSubmissionTab, withApplyTab } from './applyHandoff'
import AutoApplicationPreview, { type AutoApplicationSummary } from './AutoApplicationPreview'
import './journey.css'

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

export type JobLocation = { label: string; precision: string | null; city_election_result?: CityElectionResult | null }
export type Job = {
  id: number; title: string; url: string; apply_url?: string | null; company_id: number; company_name: string; company_name_is_employer?: boolean
  employer_company_id?: number | null
  company_domain: string | null; company_website: string | null; company_source_url: string | null
  provider: string; board_url: string | null; location_text: string | null
  locations: JobLocation[]; is_remote: boolean; work_arrangement: string | null
  employment_type: string | null; schedule: string | null; department: string | null
  last_seen_at: string; valid_through?: string | null; expired?: boolean; remote_country_codes?: string[]
  seniority: string | null; date_posted: string | null; first_seen_at: string
  salary: string | null; description: string | null; description_blocks?: DescriptionBlock[]; is_active: boolean
  closed_at?: string | null
  enrichment: Enrichment; profile_match?: ProfileMatch
  analysis_state?: AnalysisState; analysis?: PostingAnalysis | null; analysis_refreshing?: boolean
  application?: Application | null
  auto_application?: AutoApplicationSummary | null
  documents?: DocumentStatus
  employer_history?: EmployerHistory | null
  stage_reason?: StageReason | null
  emails?: JourneyEmail[]
  raw_metadata: Record<string, unknown>
}

const dateFormat = new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', year: 'numeric' })

function formatDate(value: string | null | undefined) {
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : dateFormat.format(date)
}

function postedLabel(value: string | null) {
  if (!value) return null
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const days = Math.floor((Date.now() - date.getTime()) / 86_400_000)
  const relative = days <= 0 ? 'Today' : days === 1 ? 'Yesterday' : days < 31 ? `${days} days ago` : ''
  return <time dateTime={value} title={dateFormat.format(date)}>{relative || dateFormat.format(date)}</time>
}

function sentenceCase(value: string | null | undefined) {
  const text = value?.trim().replaceAll('_', ' ') ?? ''
  return text ? text[0].toUpperCase() + text.slice(1) : ''
}

function workStyle(job: Job) {
  const key = (job.work_arrangement ?? '').toLowerCase().replace(/[\s-]+/g, '_')
  if (job.is_remote || key === 'remote') return 'Remote'
  if (key === 'hybrid') return 'Hybrid'
  if (key === 'onsite' || key === 'on_site') return 'On-site'
  return sentenceCase(job.work_arrangement)
}

function displayLeadingParty(party: string) {
  return party.split(' / ').map(name => name === 'GRÜNE' ? 'Grüne'
    : name === 'FREIE WÄHLER' ? 'Freie Wähler' : name).join(' / ')
}

type Concern = { tone: 'conflict' | 'check'; text: string }

function concerns(match: ProfileMatch): Concern[] {
  const rows: Concern[] = [
    ...match.conflicts.map(text => ({ tone: 'conflict' as const, text })),
    ...(match.prerequisite_conditions ?? []).filter(row => row.status === 'fail').map(row => ({ tone: 'conflict' as const, text: row.reason })),
    ...Object.entries(match.gates ?? {}).filter(([, gate]) => gate.status !== 'pass' && gate.reason)
      .map(([, gate]) => ({ tone: gate.status === 'fail' ? 'conflict' as const : 'check' as const, text: gate.reason })),
    ...(match.mandatory_review ? [{ tone: 'check' as const, text: 'A mandatory eligibility requirement is not shown in your profile.' }] : []),
    ...(match.language_review ? [{ tone: 'check' as const, text: 'Check your language level against the stated requirement.' }] : []),
    ...match.unknowns.map(text => ({ tone: 'check' as const, text })),
    ...(match.soft_conflicts ?? []).map(text => ({ tone: 'check' as const, text })),
  ]
  const seen = new Set<string>()
  return rows.filter(row => {
    const key = row.text.trim().toLowerCase()
    if (!key || seen.has(key)) return false
    seen.add(key)
    return true
  })
}

function verdict(match: ProfileMatch) {
  if (!match.eligible) return { tone: 'conflict', label: 'Conflicts with your profile' }
  if (match.mandatory_review) return { tone: 'check', label: 'Check eligibility first' }
  if (match.fit_tier === 'recommended') return { tone: 'strong', label: 'Strong match' }
  if (match.fit_tier === 'unlikely') return { tone: 'weak', label: 'Little overlap' }
  return { tone: 'possible', label: 'Possible match' }
}

function openSection(event: React.MouseEvent<HTMLAnchorElement>) {
  const target = document.getElementById(event.currentTarget.hash.slice(1))
  if (target instanceof HTMLDetailsElement) target.open = true
}

const COUNT_LABELS: Record<string, string> = { duties: 'Duties', must: 'Must-haves', nice: 'Nice-to-haves' }

function FitSummary({ match, profileId }: { match?: ProfileMatch; profileId: number | null }) {
  if (profileId === null) {
    return <aside className="job-fit job-fit-empty" aria-label="Fit with your profile">
      <p className="job-fit-verdict">See how this fits you</p>
      <p className="job-fit-note">Add a profile with your CV and Radius checks every duty and requirement against it.</p>
      <a className="job-fit-link" href="/profile">Create a profile</a>
    </aside>
  }
  if (!match) {
    return <aside className="job-fit job-fit-pending" aria-label="Fit with your profile">
      <p className="job-fit-verdict">Match score not ready yet</p>
      <p className="job-fit-note">This role hasn’t been scored against your selected profile yet. Check matching progress in Settings or refresh shortly.</p>
      <a className="job-fit-link" href="/settings#matching">Matching status</a>
    </aside>
  }
  if (match.pending) {
    return <aside className="job-fit job-fit-pending" aria-label="Fit with your profile" aria-busy="true">
      <p className="job-fit-verdict">{match.eligible ? 'Checking the fit…' : 'Conflicts with your profile'}</p>
      <p className="job-fit-note">{match.eligible
        ? 'The posting’s duties and requirements are being checked against your CV.'
        : 'A stated requirement or condition conflicts with your profile.'}</p>
      {!match.eligible && <FitConcerns items={concerns(match)} />}
    </aside>
  }
  if (match.unscorable) {
    return <aside className="job-fit job-fit-pending" aria-label="Fit with your profile">
      <p className="job-fit-verdict">Not enough text to score</p>
      <p className="job-fit-note">The posting lists no duties or requirements to compare with your CV, so it gets
        no score and stays out of Journey. Check the original post yourself.</p>
    </aside>
  }
  const { tone, label } = verdict(match)
  const counts = fitCounts(match)
  const context = [match.job_context?.occupation, match.job_context?.industry].filter(Boolean).join(' · ')
  return <aside className={`job-fit job-fit-${tone}`} aria-label="Fit with your profile">
    <div className="job-fit-head">
      <p className="job-fit-score" aria-label={`Match score ${match.score} of 100`}><strong>{match.score}</strong><span aria-hidden="true">/100</span></p>
      <div>
        <p className="job-fit-verdict"><span className="job-fit-dot" aria-hidden="true" />{label}</p>
        {context && <p className="job-fit-context">{context}</p>}
      </div>
    </div>
    {counts.length > 0 && <ul className="job-fit-counts" aria-label="Shown in your CV">
      {counts.map(row => <li key={row.signal}>
        <span>{COUNT_LABELS[row.signal] ?? row.label}</span>
        <span className="job-fit-meter" aria-hidden="true"><span style={{ width: `${Math.round((row.supported / Math.max(1, row.total)) * 100)}%` }} /></span>
        <strong>{row.supported} of {row.total}</strong>
      </li>)}
    </ul>}
    <FitConcerns items={concerns(match)} />
    <p className="job-fit-links">
      {counts.length > 0 && <a className="job-fit-link" href="#job-fit-checklists" onClick={openSection}>Each requirement</a>}
      <a className="job-fit-link" href="#job-score-details" onClick={openSection}>How this score was built</a>
    </p>
  </aside>
}

function FitConcerns({ items }: { items: Concern[] }) {
  if (!items.length) return null
  const shown = items.slice(0, 4)
  return <div className="job-fit-concerns">
    <p>Check before applying</p>
    <ul>{shown.map(item => <li key={item.text} className={`job-fit-concern-${item.tone}`}>
      <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true">
        {item.tone === 'conflict'
          ? <path d="M4.5 4.5 11.5 11.5M11.5 4.5 4.5 11.5" />
          : <><circle cx="8" cy="8" r="6" /><path d="M8 4.8v3.6M8 10.9v.3" /></>}
      </svg>
      <span>{item.text}</span>
    </li>)}</ul>
    {items.length > shown.length && <p className="job-fit-more">{items.length - shown.length} more in the score details</p>}
  </div>
}

function Fact({ label, children, wide = false }: { label: string; children: ReactNode; wide?: boolean }) {
  if (children === null || children === undefined || children === '') return null
  return <div className={`job-fact${wide ? ' job-fact-wide' : ''}`}><dt>{label}</dt><dd>{children}</dd></div>
}

function KeyFacts({ job }: { job: Job }) {
  const languages = job.enrichment.languages.map(row => `${row.value}${languageRequirementLabel(row)}`).join(' · ')
  const years = job.enrichment.experience_years?.value
  const experience = [years != null ? `${years}+ ${years === 1 ? 'year' : 'years'}` : '', sentenceCase(job.seniority)]
    .filter(Boolean).join(' · ')
  const employmentParts = [sentenceCase(job.employment_type), sentenceCase(job.schedule)]
    .filter(Boolean)
    .filter((value, index, list) => list.findIndex(item => item.toLowerCase() === value.toLowerCase()) === index)
  const employment = employmentParts.join(' · ')
  const employerType = job.raw_metadata.employer_type === 'agency' ? 'Recruitment agency' : ''
  const votes = [...new Map(job.locations.map(location => location.city_election_result)
    .filter((result): result is CityElectionResult => result != null && result.postal_ballots_included)
    .map(result => [result.municipality_code, result])).values()]
    .map(result => `${displayLeadingParty(result.leading_party)} ${result.leading_party_vote_share_percent.toFixed(1)}% (${result.municipality.split(',', 1)[0].trim()})`)
    .join('; ')
  const locations = job.locations.length ? job.locations.map(item => item.label) : job.location_text ? [job.location_text] : []
  const deadline = job.valid_through ? `${formatDate(job.valid_through)}${job.expired ? ' · passed' : ''}` : ''
  return <dl className="job-facts">
    <Fact label="Location" wide={locations.join(' · ').length > 24}>{locations.length ? locations.join(' · ') : null}</Fact>
    <Fact label="Work style">{workStyle(job)}</Fact>
    <Fact label="Salary">{job.salary?.trim()}</Fact>
    <Fact label="Employment">{employment}</Fact>
    <Fact label="Experience">{experience}</Fact>
    <Fact label="Languages">{languages}</Fact>
    <Fact label="Posted">{postedLabel(job.date_posted)}</Fact>
    <Fact label="Apply by">{deadline}</Fact>
    <Fact label="Remote from">{job.remote_country_codes?.length ? job.remote_country_codes.join(', ') : ''}</Fact>
    <Fact label="Team">{job.department?.trim()}</Fact>
    <Fact label="Employer">{employerType}</Fact>
    <Fact label="Local vote">{votes}</Fact>
  </dl>
}

export default function JobPage({ job, profileId, onApplicationSaved, onEmailUpdated }: {
  job: Job
  profileId: number | null
  onApplicationSaved: (application: Application) => void
  onEmailUpdated?: () => Promise<void> | void
}) {
  const [trackingError, setTrackingError] = useState('')
  const autoApp = job.auto_application ?? null
  const autoAppImportant =
    autoApp !== null && (
      autoApp.state === 'sent'
      || autoApp.state === 'uncertain'
      || autoApp.state === 'dry_run_done'
      || autoApp.state === 'awaiting_approval'
      || autoApp.state === 'needs_manual'
      || autoApp.state === 'failed'
    )
  const [sentPreviewOpen, setSentPreviewOpen] = useState(
    () => autoAppImportant || (typeof window !== 'undefined' && window.location?.hash === '#sent-application'),
  )
  useEffect(() => {
    setSentPreviewOpen(autoAppImportant || (typeof window !== 'undefined' && window.location?.hash === '#sent-application'))
  }, [autoApp?.id, autoAppImportant])
  const linkCompany = !job.company_name_is_employer || job.employer_company_id != null
  const match = job.profile_match
  const placeLine = [
    job.locations[0]?.label ?? job.location_text ?? '',
    job.locations.length > 1 ? `+${job.locations.length - 1} more` : '',
  ].filter(Boolean).join(' ')
  const style = workStyle(job)
  const showChecklists = !!match && !match.pending && !match.unscorable && (
    (match.duty_evidence?.duties.length ?? 0) > 0 || (match.requirement_observations ?? []).some(row => row.strength))
  async function markOriginalPostOpened() {
    if (profileId === null) return
    setTrackingError('')
    try {
      const application = await trackJobInteraction(API_BASE_URL, profileId, job.id, job.application, 'open_post')
      if (application) onApplicationSaved(application)
    } catch {
      setTrackingError('Could not update this role’s stage. You can set it below.')
    }
  }
  const baseApplyHref = buildJobApplyHref(job.id, profileId, typeof window !== 'undefined' ? window.location?.search ?? '' : '')
  const recommendedTab = recommendedSubmissionTab({
    documents: job.documents,
    autoApplicationChannel: autoApp?.channel,
    rawMetadata: job.raw_metadata,
    description: job.description,
    hasPostingUrl: Boolean(job.apply_url || job.url),
  })
  const docsReady = hasReadyDocuments(job.documents)
  const primaryApplyHref = withApplyTab(baseApplyHref, recommendedTab)
  const editDocsHref = withApplyTab(baseApplyHref, 'cv')

  return <article className="job-page">
    <header className="job-page-header">
      <div className="job-page-title">
        <h1>{job.title}</h1>
        <p className="job-page-org">
          {linkCompany ? <a href={`/companies/${job.company_id}${profileId !== null ? `?profile_id=${profileId}` : ''}`}>{job.company_name}</a>
            : <span>{job.company_name}</span>}
          {placeLine && <span>{placeLine}</span>}
          {style && <span>{style}</span>}
        </p>
        <div className="job-page-actions">
          {autoApp && autoApp.state === 'sent'
            ? <a className="job-page-primary" href="#sent-application" onClick={() => setSentPreviewOpen(true)}>
              {autoApp.channel === 'email' ? 'View sent email' : 'View sent application'}
            </a>
            : <>
              <a className="job-page-primary" href={primaryApplyHref}>
                {recommendedTab === 'email'
                  ? 'Review & send email'
                  : recommendedTab === 'apply'
                    ? 'Apply now'
                    : documentsActionLabel(job)}
              </a>
              {docsReady && (
                <a className="job-page-secondary" href={editDocsHref}>
                  Edit documents
                </a>
              )}
            </>}
          <a className="job-page-secondary" href={job.apply_url || job.url} target="_blank" rel="noreferrer" onClick={() => { void markOriginalPostOpened() }}>
            {job.apply_url && job.apply_url !== job.url ? 'Employer post' : 'Original post'}
            <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M6 3.5H3.5v9h9V10M9 3.5h3.5V7M12.5 3.5 7 9" /></svg>
            <span className="visually-hidden"> (opens in a new tab)</span>
          </a>
        </div>
        {trackingError && <p className="tracking-error-note" role="status">{trackingError}</p>}
      </div>
      <FitSummary match={match} profileId={profileId} />
    </header>
    {!job.is_active && <p className="job-page-closed" role="status">
      <strong>Closed</strong> This posting closed {job.closed_at ? `on ${formatDate(job.closed_at)}` : '(date unknown)'}. Details stay here for reference.
    </p>}
    <KeyFacts job={job} />
    {job.emails && job.emails.length > 0 && <section className="job-emails" aria-labelledby="job-emails-heading">
      <h2 id="job-emails-heading">Emails <span className="job-emails-count">{job.emails.length}</span></h2>
      <JourneyEmails emails={job.emails} onChanged={onEmailUpdated} />
    </section>}
    {autoApp && <section id="sent-application" className="job-sent-application" aria-labelledby="job-sent-application-heading">
      <div className="job-sent-application-head">
        <div>
          <h2 id="job-sent-application-heading">
            {autoApp.state === 'sent'
              ? autoApp.channel === 'email' ? 'Auto-sent email application' : 'Auto-sent application'
              : autoApp.state === 'dry_run_done'
                ? 'Auto-apply dry run preview'
                : autoApp.state === 'awaiting_approval'
                  ? 'Auto-apply awaiting your approval'
                  : autoApp.state === 'uncertain'
                    ? 'Auto-apply needs confirmation'
                    : autoApp.state === 'needs_manual'
                      ? 'Auto-apply needs manual intervention'
                      : autoApp.state === 'failed'
                        ? 'Auto-apply failed'
                        : 'Auto-apply record'}
          </h2>
          {autoApp.channel === 'email' && autoApp.target && (
            <p className="job-sent-application-sub">To: <code>{autoApp.target}</code></p>
          )}
        </div>
        <div className="job-sent-application-controls">
          <button
            type="button"
            className="auto-apply-secondary-btn"
            aria-expanded={sentPreviewOpen}
            onClick={() => setSentPreviewOpen(prev => !prev)}
          >
            {sentPreviewOpen ? 'Hide preview' : 'Show preview'}
          </button>
        </div>
      </div>
      {sentPreviewOpen && <AutoApplicationPreview ledgerId={autoApp.id} compactHeader onChanged={onEmailUpdated} />}
    </section>}
    <div className="job-page-body">
      <div className="job-page-main">
        {job.description ? <JobDescription blocks={job.description_blocks} text={job.description} />
          : !showChecklists && <JobPostingAnalysis state={job.analysis_state} analysis={job.analysis} refreshing={job.analysis_refreshing} />}
        {showChecklists && <details className="job-score-details" id="job-fit-checklists">
          <summary>Each requirement against your CV</summary>
          <FitChecklists match={match!} />
        </details>}
        {match && !match.pending && !match.unscorable && <details className="job-score-details" id="job-score-details">
          <summary>How this score was built</summary>
          <JobEvidence enrichment={job.enrichment} match={match} embedded />
        </details>}
      </div>
      <div className="job-page-aside">
        <ApplicationStatusPanel job={job} profileId={profileId} onSaved={onApplicationSaved} />
      </div>
    </div>
  </article>
}

function documentsActionLabel(job: Job) {
  const state = job.documents?.state ?? 'none'
  if (state === 'none') return job.is_active && !job.expired ? 'Prepare application' : 'Saved drafts'
  return 'Edit documents'
}

function ApplicationStatusPanel({ job, profileId, onSaved }: {
  job: Job; profileId: number | null; onSaved: (application: Application) => void
}) {
  const [error, setError] = useState('')
  if (profileId === null) {
    return <section className="job-status-panel">
      <p className="muted">Create a profile to track this role.</p>
      <a className="page-link" href="/profile">Create a profile →</a>
    </section>
  }
  const docs = job.documents
  const history = job.employer_history
  const auto = autoApplyLabel(job.auto_application)
  return <section className="job-status-panel" aria-label="Application status">
    <dl>
      <div className="job-status-documents"><dt>Documents</dt><dd><DocumentsPanel profileId={profileId} jobId={job.id} documents={docs}
        jobOpen={job.is_active && !job.expired} status={job.application?.status ?? 'new'} onApplied={onSaved} /></dd></div>
      <div><dt>Stage</dt><dd><StageSelect profileId={profileId} jobId={job.id} status={job.application?.status ?? 'new'}
        onSaved={application => { setError(''); onSaved(application) }} onError={setError} />
        <StageNote status={job.application?.status ?? 'new'} reason={job.stage_reason} /></dd></div>
      {auto && <div><dt>Auto-apply</dt><dd>{auto}{job.auto_application?.mode === 'dry_run' ? ' (dry run)' : ''}</dd></div>}
      <div><dt>This employer</dt><dd>{history
        ? <>Applied {relativeDate(history.last_applied_at)} for{' '}
          <a href={`/jobs/${history.job_id}?profile_id=${profileId}`}>{history.title}</a>
          {history.applied_count > 1 && ` · ${history.applied_count} applications`}</>
        : 'No earlier application'}</dd></div>
      <div><dt>Emails</dt><dd>{job.emails?.length ? <a href="#job-emails-heading">{job.emails.length} matched</a> : 'None yet'}</dd></div>
    </dl>
    {error && <p className="application-error" role="alert">{error}</p>}
  </section>
}
