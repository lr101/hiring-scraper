/** The 0–100 match badge used by Journey and Explore rows. */
export type MatchCard = {
  score: number; fit_tier?: string; matched_skills?: string[]
  pending?: boolean; refreshing?: boolean; unscorable?: boolean
}

export default function MatchScore({ match }: { match: MatchCard | null | undefined }) {
  if (!match) return <span className="journey2-score is-none" title="Not scored yet">–</span>
  if (match.pending) return <span className="journey2-score is-pending" title="Analysing the posting">…</span>
  if (match.unscorable) return <span className="journey2-score is-none" title="Too little text to score">–</span>
  const tier = match.fit_tier ?? (match.score >= 65 ? 'recommended' : match.score < 30 ? 'unlikely' : 'possible')
  return <span className={`journey2-score tier-${tier}`} title={`${match.score}/100 match${match.refreshing ? ' (updating)' : ''}`}>
    {match.score}
  </span>
}
