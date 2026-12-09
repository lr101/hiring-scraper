// Review helpers for the application inbox (review round 5, 5.8).

/** The tab and offset the applicant is looking at now (not when a mutation started). */
export class InboxViewTracker<F extends string> {
  private view: { filter: F; offset: number }

  constructor(filter: F, offset = 0) {
    this.view = { filter, offset }
  }

  /** Record a newly requested tab/page. */
  request(filter: F, offset: number): void {
    this.view = { filter, offset }
  }

  /** The page actually loaded for the current tab (e.g. clamped after the list shrank). */
  settle(filter: F, offset: number): void {
    if (this.view.filter === filter) this.view = { filter, offset }
  }

  get current(): { filter: F; offset: number } {
    return { ...this.view }
  }
}

export type KindChoice = { kind: string; source: 'rules' | 'model' }

const REVIEWABLE_KINDS = new Set(['acknowledgement', 'rejection', 'interview', 'offer', 'request', 'other'])

/**
 * When the rules and the model disagree about a mail, both kinds are offered as separate choices;
 * the chosen kind is what the preview and the mutation receive. Otherwise no choices.
 */
export function disagreeingKindChoices(item: {
  kind: string
  model_kind?: string | null
  model_status?: string | null
}): KindChoice[] {
  const modelKind = item.model_kind
  if (!modelKind || item.model_status === 'confirmed') return []
  if (modelKind === item.kind) return []
  if (!REVIEWABLE_KINDS.has(modelKind) || !REVIEWABLE_KINDS.has(item.kind)) return []
  return [
    { kind: item.kind, source: 'rules' },
    { kind: modelKind, source: 'model' },
  ]
}
