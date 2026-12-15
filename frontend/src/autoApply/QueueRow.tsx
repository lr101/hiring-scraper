import type { MouseEvent } from 'react'
import {
  formatRelativeTime,
  getItemIssue,
  totalPdfIssues,
  type AutoApplicationItem,
} from './workspaceModel'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

export type InspectorDocTab = 'cv' | 'letter' | 'email'

type Props = {
  item: AutoApplicationItem
  selected: boolean
  onSelect: (id: number, preferredTab?: InspectorDocTab) => void
}

export default function QueueRow({ item, selected, onSelect }: Props) {
  const issue = getItemIssue(item)
  const pdfIssues = totalPdfIssues(item)
  const cvDoc = item.documents_summary?.cv
  const letterDoc = item.documents_summary?.letter
  const cvHref = cvDoc?.pdf_url ? `${API}${cvDoc.pdf_url}` : null
  const letterHref = letterDoc?.pdf_url ? `${API}${letterDoc.pdf_url}` : null
  const score = item.planned_score
  const lang = item.language ? item.language.toUpperCase() : null
  const timeLabel = formatRelativeTime(item.sent_at || item.updated_at)

  function handlePdfChipClick(event: MouseEvent<HTMLAnchorElement>, kind: 'cv' | 'letter') {
    event.stopPropagation()
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.button === 1) {
      return
    }
    event.preventDefault()
    onSelect(item.id, kind)
  }

  return (
    <div
      role="option"
      tabIndex={0}
      aria-selected={selected}
      data-ledger-id={item.id}
      className={`aa-row aa-row-tone-${issue.tone}${selected ? ' is-selected' : ''}`}
      onClick={() => onSelect(item.id)}
      onKeyDown={event => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault()
          onSelect(item.id)
        }
      }}
    >
      <div className="aa-row-main">
        <div className="aa-row-top">
          {score != null && (
            <span className="aa-score-pill" title={`Match score ${score}/100`}>
              {score}
            </span>
          )}
          <span className="aa-row-title">{item.job_title || (item.job_id ? `Job #${item.job_id}` : 'Job unavailable')}</span>
          {item.company_name && <span className="aa-row-company">{item.company_name}</span>}
        </div>
        <div className="aa-row-bottom">
          <span className="aa-row-meta-tag">{item.channel === 'email' ? 'Email' : 'Web'}</span>
          {lang && <span className="aa-row-meta-tag">{lang}</span>}
          {item.mode === 'dry_run' && <span className="aa-row-meta-tag aa-row-meta-dry">Dry run</span>}
          {item.stale_inputs && <span className="aa-row-meta-tag aa-row-meta-stale">Outdated</span>}
          <span className={`aa-row-issue aa-tone-${issue.tone}`}>{issue.title}</span>
          {timeLabel && <span className="aa-row-time">{timeLabel}</span>}
        </div>
      </div>

      {(cvHref || letterHref || pdfIssues > 0) && (
        <div className="aa-row-chips">
          {pdfIssues > 0 && (
            <span className="aa-row-flag" title={`${pdfIssues} PDF check issue${pdfIssues === 1 ? '' : 's'}`}>
              ⚠ {pdfIssues}
            </span>
          )}
          {cvHref && (
            <a
              href={cvHref}
              target="_blank"
              rel="noopener noreferrer"
              className={`aa-pdf-chip${cvDoc?.pdf_issues ? ' has-issue' : ''}`}
              title="Click to preview CV in workspace · Ctrl/Cmd-click for new tab"
              onClick={event => handlePdfChipClick(event, 'cv')}
            >
              CV
            </a>
          )}
          {letterHref && (
            <a
              href={letterHref}
              target="_blank"
              rel="noopener noreferrer"
              className={`aa-pdf-chip${letterDoc?.pdf_issues ? ' has-issue' : ''}`}
              title="Click to preview Cover letter in workspace · Ctrl/Cmd-click for new tab"
              onClick={event => handlePdfChipClick(event, 'letter')}
            >
              Letter
            </a>
          )}
        </div>
      )}
    </div>
  )
}
