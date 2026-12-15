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

export function canGoBackToHref(
  historyState: unknown,
  historyLength: number,
  fallbackHref: string,
  origin = 'http://localhost',
): boolean {
  const state = historyState as { previousUrl?: unknown } | null
  return (
    typeof state?.previousUrl === 'string' &&
    historyLength > 1 &&
    normalizeLocalUrl(state.previousUrl, origin) === normalizeLocalUrl(fallbackHref, origin)
  )
}
