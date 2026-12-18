import { parseAutoApplyOrigin } from './autoApply/workspaceModel.ts'
import { isJourneyPath } from './journeyView.ts'

export type NavSection = 'directory' | 'applications' | 'auto-apply' | 'profiles' | 'settings'

export type BackTarget = {
  href: string
  label: string
  activeNav: NavSection
}

export function normalizeLocalUrl(href: string, origin = 'http://localhost'): string {
  const target = new URL(href, origin)
  const sortedParams = new URLSearchParams(
    Array.from(target.searchParams.entries()).sort(([aKey, aVal], [bKey, bVal]) =>
      aKey === bKey ? aVal.localeCompare(bVal) : aKey.localeCompare(bKey),
    ),
  )
  const search = sortedParams.toString()
  return `${target.pathname}${search ? `?${search}` : ''}${target.hash}`
}

export function readSafePreviousUrl(historyState: unknown, origin = 'http://localhost'): string | null {
  const state = historyState as { previousUrl?: unknown } | null
  if (typeof state?.previousUrl !== 'string') return null
  const raw = state.previousUrl.trim()
  if (!raw.startsWith('/') || raw.startsWith('//')) return null
  try {
    const parsed = new URL(raw, origin)
    if (parsed.origin !== origin) return null
    return `${parsed.pathname}${parsed.search}${parsed.hash}`
  } catch {
    return null
  }
}

export function canGoBackToHref(
  historyState: unknown,
  historyLength: number,
  fallbackHref: string,
  origin = 'http://localhost',
): boolean {
  const previousUrl = readSafePreviousUrl(historyState, origin)
  return (
    previousUrl !== null &&
    historyLength > 1 &&
    normalizeLocalUrl(previousUrl, origin) === normalizeLocalUrl(fallbackHref, origin)
  )
}

function normalizePathname(pathname: string): string {
  return pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname
}

function buildApplicationsBackHref(
  searchParams: URLSearchParams,
  profileId: string,
  savedJourneyHref: string | null,
): string {
  if (savedJourneyHref) return savedJourneyHref
  const query = new URLSearchParams()
  if (searchParams.has('profile_ids')) query.set('profile_ids', searchParams.get('profile_ids') ?? '')
  else if (profileId) query.set('profile_id', profileId)
  const returnStatus = searchParams.get('status')
  if (searchParams.has('statuses')) query.set('statuses', searchParams.get('statuses') ?? '')
  else if (returnStatus) query.set('status', returnStatus)
  return `/applications${query.size ? `?${query}` : ''}`
}

function buildDiscoverBackHref(kind: 'company' | 'job', search: string): string {
  const params = new URLSearchParams(search)
  params.delete('from')
  params.delete('return')
  params.delete('via')
  if (kind === 'job' && !params.has('view')) params.set('view', 'jobs')
  return `/discover${params.size ? `?${params}` : ''}`
}

function navFromJobUrl(url: URL): NavSection {
  const from = url.searchParams.get('from')
  if (from === 'auto-apply') return 'auto-apply'
  if (from === 'discover') return 'directory'
  return 'applications'
}

export function resolveDetailBackTarget({
  kind,
  id,
  search,
  profileId,
  previousUrl,
  savedJourneyHref,
  origin = 'http://localhost',
}: {
  kind: 'company' | 'job'
  id: number
  search: string
  profileId: string
  previousUrl: string | null
  savedJourneyHref: string | null
  origin?: string
}): BackTarget {
  const searchParams = new URLSearchParams(search)
  const autoApplyOrigin = kind === 'job'
    ? parseAutoApplyOrigin(search)
    : { fromAutoApply: false, viaJob: false, returnHref: '/auto-apply', returnHash: null }
  const applicationsBackHref = buildApplicationsBackHref(searchParams, profileId, savedJourneyHref)
  const discoverBackHref = buildDiscoverBackHref(kind, search)
  const safePrevious = previousUrl ? readSafePreviousUrl({ previousUrl }, origin) : null

  if (safePrevious) {
    const prev = new URL(safePrevious, origin)
    const prevPath = normalizePathname(prev.pathname)
    const isSelf = prevPath === `/${kind === 'company' ? 'companies' : 'jobs'}/${id}`
    const isOwnApply = kind === 'job' && prevPath === `/jobs/${id}/apply`

    if (!isSelf && !isOwnApply) {
      if (isJourneyPath(prevPath)) {
        return { href: safePrevious, label: 'Back to Journey', activeNav: 'applications' }
      }
      if (prevPath === '/auto-apply') {
        return {
          href: autoApplyOrigin.fromAutoApply ? autoApplyOrigin.returnHref : safePrevious,
          label: 'Back to Auto-apply',
          activeNav: 'auto-apply',
        }
      }
      if (prevPath === '/discover') {
        return { href: safePrevious, label: 'Back to Explore', activeNav: 'directory' }
      }
      if (/^\/companies\/\d+$/.test(prevPath)) {
        return { href: safePrevious, label: 'Back to company', activeNav: 'directory' }
      }
      if (/^\/jobs\/\d+$/.test(prevPath)) {
        return {
          href: safePrevious,
          label: kind === 'job' ? 'Back to previous job' : 'Back to job',
          activeNav: navFromJobUrl(prev),
        }
      }
      if (prevPath === '/profile' || prevPath.startsWith('/profile/')) {
        return { href: safePrevious, label: 'Back to Profile', activeNav: 'profiles' }
      }
      if (prevPath === '/settings') {
        return { href: safePrevious, label: 'Back to Settings', activeNav: 'settings' }
      }
      if (prevPath === '/feeds') {
        return { href: safePrevious, label: 'Back to Feeds', activeNav: 'settings' }
      }
      if (prevPath === '/locations') {
        return { href: safePrevious, label: 'Back to Search areas', activeNav: 'settings' }
      }
      return {
        href: safePrevious,
        label: 'Back',
        activeNav: kind === 'job' ? 'applications' : 'directory',
      }
    }
  }

  if (kind === 'job') {
    if (autoApplyOrigin.fromAutoApply) {
      return { href: autoApplyOrigin.returnHref, label: 'Back to Auto-apply', activeNav: 'auto-apply' }
    }
    if (searchParams.get('from') === 'discover') {
      return { href: discoverBackHref, label: 'Back to Explore', activeNav: 'directory' }
    }
    return { href: applicationsBackHref, label: 'Back to Journey', activeNav: 'applications' }
  }

  return { href: discoverBackHref, label: 'Back to Explore', activeNav: 'directory' }
}

export function resolveApplyBackTarget({
  jobId,
  search,
  profileId,
  previousUrl,
  origin = 'http://localhost',
}: {
  jobId: number
  search: string
  profileId: string
  previousUrl: string | null
  origin?: string
}): BackTarget {
  const autoApplyOrigin = parseAutoApplyOrigin(search)
  const backToAutoApplyDirect = autoApplyOrigin.fromAutoApply && !autoApplyOrigin.viaJob
  if (backToAutoApplyDirect) {
    return { href: autoApplyOrigin.returnHref, label: 'Auto-apply', activeNav: 'auto-apply' }
  }

  const jobParams = new URLSearchParams(search)
  jobParams.delete('via')
  jobParams.delete('tab')
  if (profileId) jobParams.set('profile_id', profileId)
  const backToJobHref = `/jobs/${jobId}${jobParams.size ? `?${jobParams}` : ''}`
  const fallbackActiveNav: NavSection = autoApplyOrigin.fromAutoApply
    ? 'auto-apply'
    : jobParams.get('from') === 'discover'
      ? 'directory'
      : 'applications'

  const safePrevious = previousUrl ? readSafePreviousUrl({ previousUrl }, origin) : null
  if (safePrevious) {
    const prev = new URL(safePrevious, origin)
    const prevPath = normalizePathname(prev.pathname)
    if (prevPath !== `/jobs/${jobId}/apply`) {
      if (prevPath === `/jobs/${jobId}`) {
        return { href: safePrevious, label: 'Job', activeNav: fallbackActiveNav }
      }
      if (isJourneyPath(prevPath)) {
        return { href: safePrevious, label: 'Journey', activeNav: 'applications' }
      }
      if (prevPath === '/discover') {
        return { href: safePrevious, label: 'Explore', activeNav: 'directory' }
      }
      if (prevPath === '/auto-apply') {
        return {
          href: autoApplyOrigin.fromAutoApply ? autoApplyOrigin.returnHref : safePrevious,
          label: 'Auto-apply',
          activeNav: 'auto-apply',
        }
      }
    }
  }

  return { href: backToJobHref, label: 'Job', activeNav: fallbackActiveNav }
}
