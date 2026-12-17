import { useState } from 'react'
import { invalidateCache, updateCache } from './apiCache'
import { saveApplication } from './applications'
import type { Application, ApplicationStatus } from './applications'
import {
  applyStageToPage, ownStageReason, relativeDate, stageChoices, stageHelp, stageLabel, stageReasonText, statusesOfListUrl,
} from './journeyModel'
import type { JourneyPage, StageReason } from './journeyModel'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const LIST_PREFIX = `${API}/api/v1/applications?`
const isList = (key: string) => key.startsWith(LIST_PREFIX)

/** Save a stage and update every cached view of it, so other pages show it without reloading. */
export async function saveStage(profileId: number, jobId: number, status: ApplicationStatus): Promise<Application> {
  const saved = await saveApplication(API, profileId, jobId, status)
  updateCache<JourneyPage>(isList, (page, key) => applyStageToPage(page, statusesOfListUrl(key), saved))
  updateCache<{ id: number; application?: Application | null; stage_reason?: StageReason | null }>(
    key => key.startsWith(`${API}/api/v1/jobs/${jobId}`) && key.includes(`profile_id=${profileId}`),
    job => ({ ...job, application: saved, stage_reason: ownStageReason(saved) }))
  invalidateCache(isList)
  return saved
}

const ENDED: ReadonlySet<ApplicationStatus> = new Set(['rejected', 'not_interested'])

/** What the stage means and who put the job there, e.g. "Moved by the email “Invitation…” · 2d ago". */
export function StageNote({ status, reason }: { status: ApplicationStatus; reason?: StageReason | null }) {
  const why = stageReasonText(reason, status)
  return <p className="stage-note">
    <span>{stageHelp[status]}</span>
    {why && <span className="stage-note-why">{why}{reason?.at ? ` · ${relativeDate(reason.at)}` : ''}</span>}
  </p>
}

export default function StageSelect({ profileId, jobId, status, compact = false, onSaved, onError }: {
  profileId: number
  jobId: number
  status: ApplicationStatus
  compact?: boolean
  onSaved?: (application: Application) => void
  onError?: (message: string) => void
}) {
  const [pending, setPending] = useState<ApplicationStatus | null>(null)
  const shown = pending ?? status
  const manual = stageChoices.some(choice => choice.value === shown)

  async function change(next: ApplicationStatus) {
    if (next === status || pending) return
    setPending(next)
    try {
      onSaved?.(await saveStage(profileId, jobId, next))
    } catch (reason) {
      onError?.(reason instanceof Error ? reason.message : 'Could not save the stage.')
    } finally {
      setPending(null)
    }
  }

  return <label className={`stage-select stage-${shown}${compact ? ' is-compact' : ''}${pending ? ' is-saving' : ''}`}
    onClick={event => event.stopPropagation()}>
    <span className="visually-hidden">Stage</span>
    <select value={shown} disabled={pending !== null} aria-label="Stage" title={`${stageLabel(shown)}: ${stageHelp[shown]}`}
      onChange={event => void change(event.target.value as ApplicationStatus)}>
      {!manual && <option value={shown} disabled>{stageLabel(shown)}</option>}
      <optgroup label="Moving forward">
        {stageChoices.filter(choice => !ENDED.has(choice.value)).map(choice =>
          <option key={choice.value} value={choice.value} title={stageHelp[choice.value]}>{choice.label}</option>)}
      </optgroup>
      <optgroup label="Ended">
        {stageChoices.filter(choice => ENDED.has(choice.value)).map(choice =>
          <option key={choice.value} value={choice.value} title={stageHelp[choice.value]}>{choice.label}</option>)}
      </optgroup>
    </select>
  </label>
}
