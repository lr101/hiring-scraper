// "Remember where I was": the Journey's URL plus what the URL can't hold (page, selected and
// open row, scroll), kept for the browser tab so returning from a job page or the document
// editor lands on the same row.

export type JourneyViewState = {
  href: string
  offset: number
  selected: string | null
  expanded: string | null
  scrollY: number
  /** Row at the top of the screen and its distance from the viewport top; survives layout shifts. */
  anchor?: { row: string; top: number } | null
}

const STORAGE_KEY = 'radius:journey-view:v1'

export function loadJourneyView(storage: Pick<Storage, 'getItem'> = sessionStorage): JourneyViewState | null {
  try {
    const raw = storage.getItem(STORAGE_KEY)
    const value = raw ? JSON.parse(raw) as Partial<JourneyViewState> : null
    if (!value || typeof value.href !== 'string' || !value.href.startsWith('/') || value.href.startsWith('//')) return null
    return {
      href: value.href,
      offset: Number.isSafeInteger(value.offset) && value.offset! >= 0 ? value.offset! : 0,
      selected: typeof value.selected === 'string' ? value.selected : null,
      expanded: typeof value.expanded === 'string' ? value.expanded : null,
      scrollY: typeof value.scrollY === 'number' && value.scrollY >= 0 ? value.scrollY : 0,
      anchor: value.anchor && typeof value.anchor.row === 'string' && Number.isFinite(value.anchor.top) ? value.anchor : null,
    }
  } catch {
    return null
  }
}

export function saveJourneyView(state: JourneyViewState, storage: Pick<Storage, 'setItem'> = sessionStorage) {
  try {
    storage.setItem(STORAGE_KEY, JSON.stringify(state))
  } catch {
    // Storage blocked: the Journey simply opens at its default view.
  }
}

/** Journey lives at `/` and `/applications`; anything else is another page. */
export const isJourneyPath = (pathname: string) => pathname === '/' || pathname === '' || /^\/applications\/?$/.test(pathname)

/** Search part of a Journey href, for comparing views regardless of `/` vs `/applications`. */
export const viewQuery = (href: string) => new URL(href, 'http://local').search

/**
 * Where a bare Journey visit (nav link, no query) should start: the saved view when there is
 * one. An explicit query in the address always wins.
 */
export function initialJourneySearch(currentSearch: string, saved: JourneyViewState | null) {
  if (currentSearch && currentSearch !== '?') return currentSearch
  return saved ? viewQuery(saved.href) : currentSearch
}

/** The saved view applies only to the same filters; otherwise start at the top. */
export function restorableView(currentSearch: string, saved: JourneyViewState | null) {
  if (!saved || viewQuery(saved.href) !== new URL(`http://local/${currentSearch}`).search) return null
  return saved
}
