import { useCallback, useEffect, useRef, useSyncExternalStore } from 'react'

// Stale-while-revalidate cache for GET requests. Pages render the last known response at once
// and refresh it in the background, so moving between Journey, a job and its documents never
// blanks the screen. Entries live for the tab session; a few are mirrored to sessionStorage so
// a reload also paints immediately.

export type CacheEntry<T> = { data?: T; error?: Error; at: number; stale: boolean }

const MAX_ENTRIES = 120
const STORAGE_KEY = 'radius:api-cache:v1'
const MAX_STORED_BYTES = 1_500_000

const store = new Map<string, CacheEntry<unknown>>()
const inflight = new Map<string, Promise<unknown>>()
const listeners = new Set<() => void>()
const persisted = new Set<string>()
let version = 0

function notify() {
  version += 1
  for (const listener of listeners) listener()
}

function touch(key: string, entry: CacheEntry<unknown>) {
  store.delete(key)
  store.set(key, entry)
  while (store.size > MAX_ENTRIES) {
    const oldest = store.keys().next().value
    if (oldest === undefined) break
    store.delete(oldest)
    persisted.delete(oldest)
  }
}

function hydrate() {
  if (typeof sessionStorage === 'undefined') return
  try {
    const saved = JSON.parse(sessionStorage.getItem(STORAGE_KEY) ?? '[]') as Array<[string, unknown, number]>
    for (const [key, data, at] of saved) {
      store.set(key, { data, at, stale: true })
      persisted.add(key)
    }
  } catch {
    sessionStorage.removeItem(STORAGE_KEY)
  }
}

let persistTimer: ReturnType<typeof setTimeout> | null = null
function schedulePersist() {
  if (typeof sessionStorage === 'undefined' || persistTimer) return
  persistTimer = setTimeout(() => {
    persistTimer = null
    const rows: Array<[string, unknown, number]> = []
    let size = 0
    for (const key of [...persisted].reverse()) {
      const entry = store.get(key)
      if (!entry || entry.data === undefined) continue
      const encoded = JSON.stringify([key, entry.data, entry.at])
      if (size + encoded.length > MAX_STORED_BYTES) break
      size += encoded.length
      rows.push([key, entry.data, entry.at])
    }
    try {
      sessionStorage.setItem(STORAGE_KEY, JSON.stringify(rows))
    } catch {
      sessionStorage.removeItem(STORAGE_KEY)
    }
  }, 400)
}

hydrate()

export function readCache<T>(key: string): CacheEntry<T> | undefined {
  return store.get(key) as CacheEntry<T> | undefined
}

export function writeCache<T>(key: string, data: T, { persist = false }: { persist?: boolean } = {}) {
  touch(key, { data, at: Date.now(), stale: false })
  if (persist) persisted.add(key)
  if (persisted.has(key)) schedulePersist()
  notify()
}

/** Change every cached response whose key matches; return the same object to leave it alone. */
export function updateCache<T>(match: (key: string) => boolean, change: (data: T, key: string) => T) {
  let changed = false
  for (const [key, entry] of store) {
    if (!match(key) || entry.data === undefined) continue
    const next = change(entry.data as T, key)
    if (next === entry.data) continue
    store.set(key, { ...entry, data: next })
    changed = true
  }
  if (changed) {
    schedulePersist()
    notify()
  }
}

/** Keep matching data on screen but refetch it on next use. */
export function invalidateCache(match: (key: string) => boolean) {
  let changed = false
  for (const [key, entry] of store) {
    if (!match(key) || entry.stale) continue
    store.set(key, { ...entry, stale: true })
    changed = true
  }
  if (changed) notify()
}

export function fetchCached<T>(key: string, load: () => Promise<T>, { persist = false } = {}): Promise<T> {
  const pending = inflight.get(key)
  if (pending) return pending as Promise<T>
  const request = load().then(data => {
    writeCache(key, data, { persist })
    return data
  }, (reason: unknown) => {
    const error = reason instanceof Error ? reason : new Error(String(reason))
    const previous = store.get(key)
    touch(key, { data: previous?.data, error, at: previous?.at ?? 0, stale: true })
    notify()
    throw error
  }).finally(() => { inflight.delete(key) })
  inflight.set(key, request)
  return request
}

/** Load once in the background, ignoring failures; used to warm a page before it is opened. */
export function prefetch<T>(key: string, load: () => Promise<T>, maxAgeMs = 30_000) {
  const entry = store.get(key)
  if (entry?.data !== undefined && !entry.stale && Date.now() - entry.at < maxAgeMs) return
  void fetchCached(key, load).catch(() => undefined)
}

export async function getJson<T>(url: string): Promise<T> {
  const response = await fetch(url)
  const data = await response.json().catch(() => null) as (T & { detail?: unknown }) | null
  if (!response.ok) {
    throw new Error(typeof data?.detail === 'string' ? data.detail : `Request failed (${response.status}).`)
  }
  if (data === null) throw new Error('The server returned an invalid response.')
  return data
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

function snapshot() {
  return version
}

export type CachedResource<T> = {
  data: T | undefined
  error: Error | undefined
  /** No data yet: show a skeleton. */
  loading: boolean
  /** Data is on screen and a refresh is running. */
  validating: boolean
  refresh: () => Promise<T | undefined>
}

/**
 * Read `key` from the cache and keep it fresh. Data older than `maxAgeMs` (or invalidated) is
 * refetched in the background; `pollMs` keeps refetching while the component is mounted.
 */
export function useCached<T>(key: string | null, load: () => Promise<T>, {
  maxAgeMs = 15_000, pollMs, persist = false,
}: { maxAgeMs?: number; pollMs?: number; persist?: boolean } = {}): CachedResource<T> {
  useSyncExternalStore(subscribe, snapshot, snapshot)
  const loadRef = useRef(load)
  loadRef.current = load
  const entry = key ? readCache<T>(key) : undefined

  const refresh = useCallback(async () => {
    if (!key) return undefined
    try {
      return await fetchCached(key, () => loadRef.current(), { persist })
    } catch {
      return undefined
    }
  }, [key, persist])

  const needsLoad = Boolean(key) && (!entry || entry.stale || Date.now() - entry.at > maxAgeMs)
  useEffect(() => {
    if (needsLoad && !(entry?.error && !entry.stale)) void refresh()
  }, [key, needsLoad, refresh])

  useEffect(() => {
    if (!key || !pollMs) return
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void refresh()
    }, pollMs)
    return () => window.clearInterval(timer)
  }, [key, pollMs, refresh])

  return {
    data: entry?.data,
    error: entry?.error,
    loading: Boolean(key) && entry?.data === undefined && !entry?.error,
    validating: Boolean(key && inflight.has(key)),
    refresh,
  }
}
