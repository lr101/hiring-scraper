export type JourneyViewState = {
  href: string
  offset: number
  selected: string | null
  expanded: string | null
  scrollY: number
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
  }
}

export const isJourneyPath = (pathname: string) => pathname === '/' || pathname === '' || /^\/applications\/?$/.test(pathname)

export const viewQuery = (href: string) => new URL(href, 'http://local').search

export function initialJourneySearch(currentSearch: string, saved: JourneyViewState | null) {
  if (currentSearch && currentSearch !== '?') return currentSearch
  return saved ? viewQuery(saved.href) : currentSearch
}

export function restorableView(currentSearch: string, saved: JourneyViewState | null) {
  if (!saved || viewQuery(saved.href) !== new URL(`http://local/${currentSearch}`).search) return null
  return saved
}
