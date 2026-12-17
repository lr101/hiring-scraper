import { useState } from 'react'
import { getJson, useCached } from './apiCache'
import { applicationStartLink } from './applicationDocuments'
import type { Application, ApplicationStatus } from './applications'
import { JobDescription } from './JobDescription'
import type { Job as DetailJob } from './JobPage'
import { jobDetailUrl, relativeDate, stageLabel } from './journeyModel'
import MatchScore from './MatchScore'
import { SkeletonLine } from './Skeleton'
import type { MatchCard } from './MatchScore'
import { saveStage } from './StageSelect'
import { useSwipeDismiss } from './useSwipeDismiss'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

// Explore lists the same rows as Journey, for jobs you have not decided on yet: one click puts a
// job in "To apply", a swipe left dismisses it, and a click opens the description in place.

export type ExploreJob = {
  id: number
  title: string
  company_name: string
  location_text: string | null
  url: string
  is_active: boolean
  posting_status: 'open' | 'closed'
  is_remote: boolean
  work_arrangement: string | null
  employment_type: string | null
  salary: string | null
  date_posted: string | null
  first_seen_at: string
  profile_id?: number
  profile_match?: MatchCard | null
  application?: Application | null
}

const UNDECIDED: ReadonlySet<ApplicationStatus> = new Set(['new'])

function workLabel(job: ExploreJob) {
  if (job.is_remote || job.work_arrangement === 'remote') return 'Remote'
  if (job.work_arrangement === 'hybrid') return 'Hybrid'
  if (job.work_arrangement === 'onsite' || job.work_arrangement === 'on_site') return 'On-site'
  return null
}

export function ExploreRow({ job, href, expanded, onToggle, onSaved, onError, onOpenOriginal }: {
  job: ExploreJob
  href: string
  expanded: boolean
  onToggle: () => void
  onSaved: (job: ExploreJob, application: Application) => void
  onError: (message: string) => void
  onOpenOriginal: () => void
}) {
  const profileId = job.profile_id
  const status = job.application?.status
  const tracked = status !== undefined && !UNDECIDED.has(status)
  const closed = !job.is_active || job.posting_status === 'closed'
  const [saving, setSaving] = useState(false)

  async function save(next: ApplicationStatus) {
    if (!profileId) return false
    try {
      onSaved(job, await saveStage(profileId, job.id, next))
      return true
    } catch (reason) {
      onError(reason instanceof Error ? reason.message : 'Could not save this job.')
      return false
    }
  }

  async function addToApply() {
    if (saving) return
    setSaving(true)
    await save('open')
    setSaving(false)
  }

  const swipe = useSwipeDismiss({ enabled: Boolean(profileId) && status !== 'not_interested', onDismiss: () => save('not_interested') })
  const meta = [job.company_name, job.location_text, workLabel(job), closed ? 'Posting closed' : null].filter(Boolean).join(' · ')
  const date = job.date_posted ?? job.first_seen_at

  return <li data-row={job.id} className={`journey2-row${expanded ? ' is-expanded' : ''}${closed ? ' is-closed' : ''}${swipe.offset ? ' is-swiping' : ''}`}>
    {swipe.offset < 0 && <span className={`journey2-swipe-cue${swipe.armed ? ' is-armed' : ''}`} aria-hidden="true">Not interested</span>}
    <div className="journey2-row-line" style={swipe.style} {...swipe.handlers}>
      <button type="button" className="journey-row-main" aria-expanded={expanded} onClick={onToggle}>
        {profileId && <MatchScore match={job.profile_match} />}
        <span className="journey2-row-text">
          <span className="journey2-row-title">{job.title}</span>
          <span className="journey2-row-meta">{meta}</span>
        </span>
        <span className="journey2-signals">
          {job.salary && <span className="journey2-signal tone-muted">{job.salary}</span>}
          {tracked && <span className="journey2-signal tone-ok" title="Already in your Journey">In Journey · {stageLabel(status)}</span>}
        </span>
      </button>
      {profileId && !tracked && <button type="button" className="journey2-button is-primary explore2-add" disabled={saving}
        title="Add to Journey under To apply" onClick={() => void addToApply()}>{saving ? 'Saving…' : '+ To apply'}</button>}
      <time className="journey2-row-date" dateTime={date} title={job.date_posted ? 'Posted' : 'Found'}>{relativeDate(date)}</time>
    </div>
    {expanded && <ExploreDetail job={job} href={href} onOpenOriginal={onOpenOriginal}
      onDismiss={profileId && status !== 'not_interested' ? () => void swipe.dismiss() : undefined} />}
  </li>
}

function ExploreDetail({ job, href, onOpenOriginal, onDismiss }: {
  job: ExploreJob; href: string; onOpenOriginal: () => void; onDismiss?: () => void
}) {
  const url = job.profile_id ? jobDetailUrl(API, job.id, job.profile_id) : `${API}/api/v1/jobs/${job.id}`
  const detail = useCached(url, () => getJson<DetailJob>(url), { maxAgeMs: 60_000 })
  const [full, setFull] = useState(false)
  const data = detail.data
  const facts = [job.salary, job.employment_type?.replaceAll('_', ' '), workLabel(job),
    job.date_posted ? `Posted ${relativeDate(job.date_posted)}` : `Found ${relativeDate(job.first_seen_at)}`].filter(Boolean)
  const skills = job.profile_match?.matched_skills ?? []
  return <div className="journey2-detail">
    {facts.length > 0 && <p className="journey2-detail-facts">{facts.join(' · ')}</p>}
    {skills.length > 0 && <p className="journey2-detail-skills"><strong>Matches</strong> {skills.join(' · ')}</p>}
    <div className={`journey2-description${full ? ' is-full' : ''}`}>
      {data?.description ? <JobDescription blocks={data.description_blocks} text={data.description} />
        : <p className="journey2-detail-facts">{detail.loading ? 'Loading description…' : 'No description stored for this posting.'}</p>}
    </div>
    {data?.description && <button type="button" className="journey2-link journey2-description-toggle"
      onClick={() => setFull(value => !value)}>{full ? 'Show less' : 'Show full description'}</button>}
    <nav className="journey2-detail-actions" aria-label="Job actions">
      {job.profile_id && <a className="journey2-button is-primary" href={applicationStartLink(job.id, job.profile_id)}>Apply in Radius</a>}
      <a className="journey2-button" href={href}>Open job</a>
      {job.url && <a className="journey2-button" href={job.url} target="_blank" rel="noreferrer" onClick={onOpenOriginal}>Original post ↗</a>}
      {onDismiss && <button type="button" className="journey2-button explore2-dismiss" onClick={onDismiss}>Not interested</button>}
    </nav>
  </div>
}

export function ExploreRowsSkeleton({ label }: { label: string }) {
  return <ol className="journey2-rows" aria-busy="true" aria-label={label}>
    {Array.from({ length: 6 }, (_, index) => <li key={index} className="journey2-row is-skeleton">
      <div className="journey2-row-line"><SkeletonLine width="55%" height={14} /><SkeletonLine width="25%" height={12} /></div>
    </li>)}
  </ol>
}
