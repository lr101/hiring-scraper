import { useEffect, useState } from 'react'
import { canGoBackToHref, normalizeLocalUrl } from './navigation.ts'

export const NAVIGATION_EVENT = 'radius:navigate'
export { canGoBackToHref, normalizeLocalUrl }

export function goBackOrNavigate(fallbackHref: string) {
  if (canGoBackToHref(window.history.state, window.history.length, fallbackHref, window.location.origin)) {
    window.history.back()
    return
  }
  navigateTo(fallbackHref)
}

export function navigateTo(href: string, { replace = false }: { replace?: boolean } = {}) {
  const target = new URL(href, window.location.origin)
  if (target.origin !== window.location.origin) {
    window.location.href = target.href
    return
  }
  const nextUrl = `${target.pathname}${target.search}${target.hash}`
  const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`
  if (nextUrl === currentUrl) return
  if (replace) {
    window.history.replaceState(window.history.state, '', nextUrl)
  } else {
    window.history.pushState({ previousUrl: currentUrl }, '', nextUrl)
  }
  window.dispatchEvent(new Event(NAVIGATION_EVENT))
  if (target.hash) {
    window.dispatchEvent(new HashChangeEvent('hashchange'))
  } else {
    window.scrollTo({ top: 0, behavior: 'auto' })
  }
}

export function shouldInterceptLink(event: MouseEvent, anchor: HTMLAnchorElement): boolean {
  if (event.defaultPrevented || event.button !== 0) return false
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return false
  if (anchor.target && anchor.target !== '_self') return false
  if (anchor.hasAttribute('download')) return false
  const rawHref = anchor.getAttribute('href')
  if (!rawHref || rawHref.startsWith('#') || rawHref.startsWith('mailto:') || rawHref.startsWith('tel:')) return false
  const url = new URL(anchor.href, window.location.origin)
  if (url.origin !== window.location.origin) return false
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/cv-templates/')) return false
  return true
}

export function usePathname(): string {
  const [locationKey, setLocationKey] = useState(
    () => `${window.location.pathname}${window.location.search}`,
  )

  useEffect(() => {
    const sync = () => setLocationKey(`${window.location.pathname}${window.location.search}`)
    const onClick = (event: MouseEvent) => {
      const target = event.target as HTMLElement | null
      const anchor = target?.closest('a')
      if (!anchor || !shouldInterceptLink(event, anchor)) return
      const url = new URL(anchor.href, window.location.origin)
      if (url.pathname === window.location.pathname && url.search === window.location.search && url.hash) {
        return
      }
      event.preventDefault()
      navigateTo(anchor.href)
    }
    window.addEventListener('popstate', sync)
    window.addEventListener(NAVIGATION_EVENT, sync)
    document.addEventListener('click', onClick)
    return () => {
      window.removeEventListener('popstate', sync)
      window.removeEventListener(NAVIGATION_EVENT, sync)
      document.removeEventListener('click', onClick)
    }
  }, [])

  return new URL(locationKey, window.location.origin).pathname
}
