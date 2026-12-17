import { emailKindLabel, relativeDate } from './journeyModel'
import type { JourneyEmail } from './journeyModel'

export default function JourneyEmails({ emails, loading = false, emptyText = 'No emails matched to this job yet.' }: {
  emails: JourneyEmail[] | undefined
  loading?: boolean
  emptyText?: string
}) {
  if (!emails?.length) return <p className="journey-emails-empty">{loading ? 'Loading emails…' : emptyText}</p>
  return <ul className="journey-emails">
    {emails.map(email => <li key={email.id} className={`journey-email kind-${email.kind}`}>
      <details>
        <summary>
          <span className="journey-email-kind">{emailKindLabel[email.kind]}</span>
          <span className="journey-email-subject">{email.subject || '(no subject)'}</span>
          <span className="journey-email-from">{email.from_address}</span>
          <time dateTime={email.received_at} title={new Date(email.received_at).toLocaleString()}>
            {relativeDate(email.received_at)}
          </time>
        </summary>
        <p className="journey-email-snippet">{email.snippet || 'No preview text was stored for this email.'}</p>
      </details>
    </li>)}
  </ul>
}
