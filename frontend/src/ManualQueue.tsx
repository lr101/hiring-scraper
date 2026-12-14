import { useState } from 'react'

type Mode = 'dry_run' | 'live'

const modes = { dry_run: 'Dry run', live: 'Live' }
const labels: Record<string, string> = {
  documents: 'PDF layout',
  findings: 'High-severity findings',
  draft: 'Unverified draft',
  captcha: 'CAPTCHA',
  form: 'Open to complete',
  channel: 'Unclear application route',
  language: 'Unclear language',
  base_cv: 'Missing base CV',
  edits: 'Hand-edited documents',
  combined_pdf: 'Single PDF required',
  website: 'Website needs attention',
  bounced: 'Bounced email',
  other: 'Other',
}

const guidance: Record<string, string> = {
  documents: 'Check the PDF details below. Radius can shorten AI drafts for layout issues. Rechecking the same inputs does not reset the repair limit.',
  draft: 'Run full preparation again from the job page so Radius can verify a replacement.',
  findings: 'Open the job to review the flagged claims before applying.',
  base_cv: 'Add a confirmed base CV in the requested language to your profile, then re-evaluate.',
  edits: 'Keep your edits and use live approval to review current documents before sending.',
  form: 'Complete the application on the employer’s website or review website automation in Configuration.',
  captcha: 'Open the employer’s website to complete verification. Check whether an application was saved before submitting.',
  website: 'Check the employer’s portal for a saved or submitted application before continuing.',
  combined_pdf: 'The employer requests a single PDF. Combine the requested documents and apply manually.',
}

export type ManualSummary = {
  manual_counts: Record<Mode, number>
  blockers: Record<string, number>
  recheck: { running: boolean; checked: number; queued: number; mode: Mode } | null
}

type Props = {
  summary: ManualSummary
  mode: Mode
  blocker: string
  disabledReason: string
  requireApproval: boolean
  onFilter: (mode: Mode, blocker: string) => void
  onRecheck: () => Promise<void>
}

export default function ManualQueue({ summary, mode, blocker, disabledReason, requireApproval, onFilter, onRecheck }: Props) {
  const [confirming, setConfirming] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const scan = summary.recheck?.mode === mode ? summary.recheck : null
  const reasons = Object.entries(summary.blockers).sort((a, b) => b[1] - a[1])
  const count = summary.manual_counts[mode]

  async function recheck() {
    setError('')
    if (mode === 'live' && !confirming) {
      setConfirming(true)
      return
    }
    setConfirming(false)
    setBusy(true)
    try {
      await onRecheck()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start re-evaluation.')
    } finally {
      setBusy(false)
    }
  }

  return <section className="manual-queue" aria-label="Manual application reasons">
    <div className="auto-apply-activity-head">
      <div className="auto-apply-filters" role="group" aria-label="Show applications by mode">
        {(['live', 'dry_run'] as const).map(value =>
          <button type="button" key={value} aria-pressed={mode === value} className={mode === value ? 'active' : ''}
            onClick={() => onFilter(value, '')}>{modes[value]} ({summary.manual_counts[value]})</button>
        )}
      </div>
      {count > 0 && !scan?.running && <div className="auto-apply-mailbox">
        {confirming && <button type="button" className="text-button" onClick={() => setConfirming(false)}>Cancel</button>}
        <button type="button" className="auto-apply-secondary-btn" disabled={busy || Boolean(disabledReason)}
          onClick={() => void recheck()}>
          {busy ? 'Starting…' : confirming ? 'Confirm live re-evaluation' : 'Re-evaluate all'}
        </button>
      </div>}
    </div>
    {count > 0 && <p className="settings-note">
      {disabledReason || (mode === 'dry_run'
        ? 'All dry runs in Needs manual will be checked. No applications will be sent.'
        : 'All live applications in Needs manual will be checked. ' + (requireApproval
          ? 'Eligible applications will wait for your approval.'
          : 'Eligible applications may be sent automatically.'))}
      {!disabledReason && ' Attempted and reserved applications stay on hold.'}
      {confirming && ' Mark applications you completed outside Radius as sent before continuing.'}
    </p>}
    {error && <p className="settings-error" role="alert">{error}</p>}
    {scan && <p className="settings-note" role="status">
      {scan.running ? 'Re-evaluating in batches' : 'Last review complete'} · {scan.checked} checked · {scan.queued} queued for preparation
    </p>}
    {(count > 0 || blocker) && <div className="auto-apply-filters" role="group" aria-label="Filter by reason">
      <button type="button" className={!blocker ? 'active' : ''} aria-pressed={!blocker}
        onClick={() => onFilter(mode, '')}>All reasons ({count})</button>
      {reasons.map(([key, total]) =>
        <button type="button" key={key} className={blocker === key ? 'active' : ''} aria-pressed={blocker === key}
          onClick={() => onFilter(mode, key)}>{labels[key] ?? key} ({total})</button>
      )}
    </div>}
    {guidance[blocker] && <p className="settings-note">{guidance[blocker]}</p>}
  </section>
}
