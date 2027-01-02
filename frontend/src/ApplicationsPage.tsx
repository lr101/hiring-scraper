import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import SiteHeader from './SiteHeader'
import JobPage, { type Job } from './JobPage'
import StageSelect, { saveStage } from './StageSelect'
import DocumentsPanel from './DocumentsPanel'
import AutoApplicationPreview from './AutoApplicationPreview'
import { JobDescription } from './JobDescription'
import { getJson, invalidateCache, prefetch, useCached, writeCache } from './apiCache'
import { JOURNEY_SEARCH_MAX_LENGTH as SEARCH_MAX_LENGTH, normalizeJourneySearch } from './applications'
import type { Application } from './applications'
import {
  autoApplyLabel, bucketCount, bucketHelp, documentCopy, documentLabel, jobDetailUrl, journeyBuckets, journeyListUrl,
  mailBadgeMeta, readBucket, relativeDate, rowIsBusy, rowUpdatedAt, stageLabel, stageReasonText,
} from './journeyModel'
import type { BucketKey, JourneyPage, JourneyRow } from './journeyModel'
import type { Profile } from './profile'
import { SkeletonLine } from './Skeleton'
import MatchScore from './MatchScore'
import { useSwipeDismiss } from './useSwipeDismiss'
import { applicationStartLink } from './applicationDocuments'
import { hasReadyDocuments, recommendedSubmissionTab, withApplyTab } from './applyHandoff'
import { changeLabel, emptySeen, loadSeen, markSeen, saveSeen, untrackedOldRows } from './journeySeen'
import type { SeenStore, SignatureRow } from './journeySeen'
import type { JourneyViewState } from './journeyView'
import { initialJourneySearch, isJourneyPath, loadJourneyView, restorableView, saveJourneyView } from './journeyView'
import './journey.css'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
const PAGE_SIZE = 50
const SEARCH_DELAY_MS = 250
const LAYOUT_KEY = 'radius:journey-layout'
const sortModes = [
  { value: 'match', label: 'Best match' },
  { value: 'posted', label: 'Posted' },
  { value: 'discovered', label: 'Discovered' },
] as const
type SortMode = typeof sortModes[number]['value']
type Layout = 'split' | 'list'
type SavedProfile = Profile & { id: number }

const PROFILES_URL = `${API}/api/v1/profiles`
const loadProfiles = () => getJson<{ items: SavedProfile[] }>(PROFILES_URL)
const rowKey = (row: Pick<JourneyRow, 'profile_id' | 'id'>) => `${row.profile_id}:${row.id}`

async function loadJourney(url: string): Promise<JourneyPage> {
  let response = await fetch(url)
  if (response.status === 409) {
    await response.body?.cancel()
    response = await fetch(url)
  }
  const data = await response.json().catch(() => null) as (JourneyPage & { detail?: unknown }) | null
  if (!response.ok || !data) throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not load your Journey.')
  return data
}

function useWideScreen() {
  const query = '(min-width: 1080px)'
  const [wide, setWide] = useState(() => window.matchMedia(query).matches)
  useEffect(() => {
    const media = window.matchMedia(query)
    const sync = () => setWide(media.matches)
    media.addEventListener('change', sync)
    return () => media.removeEventListener('change', sync)
  }, [])
  return wide
}

function jobHref(row: JourneyRow) {
  return `/jobs/${row.id}?${new URLSearchParams({ profile_id: String(row.profile_id), from: 'applications' })}`
}

function prefetchJob(row: JourneyRow) {
  const url = jobDetailUrl(API, row.id, row.profile_id)
  prefetch(url, () => getJson<Job>(url))
}

export default function ApplicationsPage() {
  const [initial] = useState(() => {
    const saved = loadJourneyView()
    const search = initialJourneySearch(window.location.search, saved)
    return { params: new URLSearchParams(search), restore: restorableView(search, saved) }
  })
  const { params, restore } = initial
  const [bucket, setBucket] = useState<BucketKey>(() => readBucket(params))
  const [sortBy, setSortBy] = useState<SortMode>(() => sortModes.find(item => item.value === params.get('sort'))?.value ?? 'match')
  const [searchInput, setSearchInput] = useState(() => (params.get('q') ?? '').slice(0, SEARCH_MAX_LENGTH))
  const [search, setSearch] = useState(() => normalizeJourneySearch(params.get('q') ?? ''))
  const [offset, setOffset] = useState(() => restore?.offset ?? 0)
  const [layout, setLayout] = useState<Layout>(() => localStorage.getItem(LAYOUT_KEY) === 'list' ? 'list' : 'split')
  const wide = useWideScreen()
  const split = layout === 'split' && wide
  const [selected, setSelected] = useState<string | null>(() => restore?.selected ?? null)
  const [expanded, setExpanded] = useState<string | null>(() => restore?.expanded ?? null)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [regenerating, setRegenerating] = useState(false)
  const [guideOpen, setGuideOpen] = useState(() => localStorage.getItem(GUIDE_KEY) === '1')
  function toggleGuide() {
    setGuideOpen(value => {
      localStorage.setItem(GUIDE_KEY, value ? '0' : '1')
      return !value
    })
  }
  const listRef = useRef<HTMLOListElement>(null)

  const profilesResource = useCached(PROFILES_URL, loadProfiles, { maxAgeMs: 300_000, persist: true })
  const profiles = profilesResource.data?.items
  const [profileChoice, setProfileChoice] = useState<number[] | null>(() => {
    const raw = params.get('profile_ids') ?? params.get('profile_id')
    return raw ? raw.split(',').map(Number).filter(Number.isSafeInteger) : null
  })
  const activeProfileIds = useMemo(() => {
    if (!profiles) return []
    const valid = profiles.map(profile => profile.id)
    const chosen = (profileChoice ?? valid).filter(id => valid.includes(id))
    return chosen.length ? chosen : valid
  }, [profiles, profileChoice])
  const profileKey = activeProfileIds.join(',')

  const listUrl = profileKey ? journeyListUrl(API, profileKey, bucket, sortBy, offset, search, PAGE_SIZE) : null
  const [busy, setBusy] = useState(false)
  const list = useCached(listUrl, () => loadJourney(listUrl!), {
    maxAgeMs: 10_000, pollMs: busy ? 5_000 : 30_000, persist: offset === 0 && !search,
  })
  const page = list.data
  const rows = page?.items ?? []
  const lastCounts = useRef<{ key: string; counts: JourneyPage['counts']; needsYou?: number } | null>(null)
  const countsKey = `${profileKey}|${search}`
  if (page?.counts) lastCounts.current = { key: countsKey, counts: page.counts, needsYou: page.needs_you_count }
  const needsYou = lastCounts.current?.key === countsKey ? lastCounts.current.needsYou : undefined
  const counts = page?.counts ?? (lastCounts.current?.key === countsKey ? lastCounts.current.counts : undefined)
  useEffect(() => { setBusy(rows.some(rowIsBusy) || page?.matching_pending === true) }, [rows, page?.matching_pending])

  const selectedRow = rows.find(row => rowKey(row) === selected) ?? null
  const openRow = split ? selectedRow : rows.find(row => rowKey(row) === expanded) ?? null

  const [seen, setSeen] = useState<SeenStore>(() => {
    const stored = loadSeen()
    if (stored) return stored
    const fresh = emptySeen()
    saveSeen(fresh)
    return fresh
  })
  const see = useCallback((seenRows: SignatureRow[]) => {
    if (!seenRows.length) return
    setSeen(current => {
      const next = markSeen(current, seenRows)
      if (next !== current) saveSeen(next)
      return next
    })
  }, [])
  useEffect(() => { if (page) see(untrackedOldRows(seen, page.items)) }, [page, seen, see])
  useEffect(() => { if (openRow) see([openRow]) }, [openRow, see])
  const unread = rows.filter(row => changeLabel(seen, row) !== null)

  useEffect(() => {
    if (!split || !rows.length) return
    if (!selected || !rows.some(row => rowKey(row) === selected)) setSelected(rowKey(rows[0]))
  }, [split, rows, selected])

  useEffect(() => {
    const url = new URL(window.location.href)
    for (const key of ['status', 'statuses', 'profile_id']) url.searchParams.delete(key)
    if (bucket === 'review') url.searchParams.delete('view')
    else url.searchParams.set('view', bucket)
    if (sortBy === 'match') url.searchParams.delete('sort')
    else url.searchParams.set('sort', sortBy)
    if (search) url.searchParams.set('q', search)
    else url.searchParams.delete('q')
    if (profileChoice && profiles && profileChoice.length !== profiles.length) url.searchParams.set('profile_ids', profileKey)
    else url.searchParams.delete('profile_ids')
    window.history.replaceState(window.history.state, '', url)
  }, [bucket, sortBy, search, profileChoice, profiles, profileKey])

  const viewRef = useRef({ offset, selected, expanded })
  viewRef.current = { offset, selected, expanded }
  const restoredScroll = useRef(restore === null)
  const persistView = useCallback(() => {
    if (!restoredScroll.current || !isJourneyPath(window.location.pathname)) return
    const href = `${window.location.pathname}${window.location.search}`
    saveJourneyView({ href, ...viewRef.current, scrollY: Math.round(window.scrollY), anchor: scrollAnchor(listRef.current, viewRef.current.selected) })
  }, [])
  useEffect(() => { persistView() }, [offset, selected, expanded, bucket, sortBy, search, profileKey, persistView])
  useEffect(() => {
    let frame = 0
    const onScroll = () => { cancelAnimationFrame(frame); frame = requestAnimationFrame(persistView) }
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => { cancelAnimationFrame(frame); window.removeEventListener('scroll', onScroll) }
  }, [persistView])
  const stopRestoring = useRef<(() => void) | null>(null)
  useEffect(() => {
    if (restoredScroll.current || stopRestoring.current || !page || !restore) return
    if (restore.selected) rowElement(listRef.current, restore.selected)?.querySelector<HTMLElement>('.journey-row-main')?.focus({ preventScroll: true })
    stopRestoring.current = restoreScroll(listRef, restore, () => { restoredScroll.current = true })
  }, [page, restore])
  useEffect(() => () => stopRestoring.current?.(), [])
  useEffect(() => {
    const previous = window.history.scrollRestoration
    window.history.scrollRestoration = 'manual'
    return () => { window.history.scrollRestoration = previous }
  }, [])

  useEffect(() => {
    const next = normalizeJourneySearch(searchInput)
    if (next === search) return
    const timer = window.setTimeout(() => { setSearch(next); setOffset(0) }, SEARCH_DELAY_MS)
    return () => window.clearTimeout(timer)
  }, [searchInput, search])

  useEffect(() => {
    if (!page || !profileKey || offset + rows.length >= page.total) return
    const next = journeyListUrl(API, profileKey, bucket, sortBy, offset + PAGE_SIZE, search, PAGE_SIZE)
    prefetch(next, () => loadJourney(next))
  }, [page, profileKey, bucket, sortBy, offset, search, rows.length])

  useEffect(() => { if (selectedRow) prefetchJob(selectedRow) }, [selectedRow])

  function chooseBucket(next: BucketKey) {
    setBucket(next)
    setOffset(0)
    setExpanded(null)
    setSelected(null)
    setNotice('')
  }

  function warmBucket(next: BucketKey) {
    if (!profileKey || next === bucket) return
    const url = journeyListUrl(API, profileKey, next, sortBy, 0, search, PAGE_SIZE)
    prefetch(url, () => loadJourney(url))
  }

  function toggleRow(row: JourneyRow) {
    const key = rowKey(row)
    setSelected(key)
    if (!split) setExpanded(current => current === key ? null : key)
  }

  const onStageSaved = useCallback((row: JourneyRow, application: Application) => {
    see([{ ...row, application }])
    if (application.status !== row.application.status) setNotice(`${row.title} moved to ${stageLabel(application.status)}.`)
  }, [see])

  const keyState = useRef({ rows, selected, split })
  keyState.current = { rows, selected, split }
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      const target = event.target as HTMLElement | null
      if (event.metaKey || event.ctrlKey || event.altKey) return
      if (target && target.closest('input, select, textarea, [contenteditable="true"]')) return
      const { rows: current, selected: chosen, split: isSplit } = keyState.current
      if (!current.length) return
      const index = current.findIndex(row => rowKey(row) === chosen)
      const move = (delta: number) => {
        event.preventDefault()
        const next = current[Math.max(0, Math.min(current.length - 1, (index < 0 ? -delta : index) + delta))]
        const key = rowKey(next)
        setSelected(key)
        if (!isSplit) setExpanded(open => open ? key : open)
        listRef.current?.querySelector<HTMLElement>(`[data-row="${key}"] .journey-row-main`)?.focus({ preventScroll: false })
      }
      if (event.key === 'j' || event.key === 'ArrowDown') move(1)
      else if (event.key === 'k' || event.key === 'ArrowUp') move(-1)
      else if ((event.key === 'Enter' || event.key === 'o') && index >= 0 && !isSplit && !target?.closest('button, a')) {
        event.preventDefault()
        setExpanded(open => open === chosen ? null : chosen)
      } else if (event.key === 'Escape') setExpanded(null)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  async function regenerateOutdated() {
    if (regenerating) return
    setRegenerating(true)
    setError('')
    try {
      let queued = 0
      for (const profileId of activeProfileIds) {
        const response = await fetch(`${API}/api/v1/profiles/${profileId}/application-documents/regenerate-stale`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode: 'full' }),
        })
        const data = await response.json().catch(() => ({})) as { detail?: string; queued?: number }
        if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not regenerate outdated documents.')
        queued += Number(data.queued ?? 0)
      }
      setNotice(queued ? `Regenerating ${queued} ${queued === 1 ? 'application' : 'applications'}.` : 'Nothing to regenerate.')
      invalidateCache(key => key.startsWith(`${API}/api/v1/applications?`))
      void list.refresh()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not regenerate outdated documents.')
    } finally {
      setRegenerating(false)
    }
  }

  function chooseLayout(next: Layout) {
    setLayout(next)
    localStorage.setItem(LAYOUT_KEY, next)
    setExpanded(null)
  }

  const total = page?.total ?? 0
  const outdated = page?.stale_documents?.stale_count ?? 0
  const noProfiles = profiles !== undefined && profiles.length === 0

  return <div className="app-shell"><SiteHeader active="applications" />
    <main id="main-content" className={`content journey2${split ? ' is-split' : ''}`}>
      {noProfiles ? <section className="journey2-empty">
        <h1>Start with a profile</h1>
        <p>Radius matches jobs against your CV. <a href="/profile/new">Create a profile →</a></p>
      </section> : <>
        <header className="journey2-toolbar">
          <nav className="journey2-tabs" aria-label="Filter by stage">
            {journeyBuckets.map(item => {
              const count = bucketCount(item.key, counts, needsYou)
              return <button key={item.key} type="button" aria-pressed={bucket === item.key}
                className={bucket === item.key ? 'is-active' : ''}
                onMouseEnter={() => warmBucket(item.key)} onFocus={() => warmBucket(item.key)}
                title={bucketHelp[item.key]} onClick={() => chooseBucket(item.key)}>
                {item.label}{count !== null ? <span className="journey2-count">{count}</span>
                  : <span className="journey2-count is-placeholder is-loading" aria-hidden="true" />}
              </button>
            })}
          </nav>
          <div className="journey2-tools">
            <input type="search" className="journey2-search" placeholder="Search" value={searchInput}
              maxLength={SEARCH_MAX_LENGTH} aria-label="Search your Journey"
              onChange={event => setSearchInput(event.target.value)} />
            <select className="journey2-select" aria-label="Sort" value={sortBy}
              onChange={event => { setSortBy(event.target.value as SortMode); setOffset(0) }}>
              {sortModes.map(mode => <option key={mode.value} value={mode.value}>{mode.label}</option>)}
            </select>
            {profiles && profiles.length > 1 && <select className="journey2-select" aria-label="Profile"
              value={profileChoice && profileChoice.length === 1 ? String(profileChoice[0]) : ''}
              onChange={event => { setProfileChoice(event.target.value ? [Number(event.target.value)] : null); setOffset(0) }}>
              <option value="">All profiles</option>
              {profiles.map(profile => <option key={profile.id} value={profile.id}>{profile.name}</option>)}
            </select>}
            <button type="button" className="journey2-auto journey2-guide-toggle" aria-expanded={guideOpen}
              aria-controls="journey-guide" onClick={toggleGuide}>{guideOpen ? 'Hide stage guide' : 'How stages work'}</button>
            {wide && <div className="journey2-layout" role="group" aria-label="Layout">
              <button type="button" aria-pressed={layout === 'split'} title="List with preview pane"
                onClick={() => chooseLayout('split')}>Preview</button>
              <button type="button" aria-pressed={layout === 'list'} title="Expand rows in place"
                onClick={() => chooseLayout('list')}>Expand</button>
            </div>}
          </div>
        </header>

        {guideOpen && <StageGuide />}

        {(error || list.error || notice || outdated > 0 || page?.matching_pending || unread.length > 0) && <div className="journey2-notes" role="status">
          {(error || (list.error && !page)) && <span className="is-error">{error || list.error?.message}</span>}
          {notice && <span>{notice}</span>}
          {page?.matching_pending && <span className="is-muted">Updating matches…</span>}
          {outdated > 0 && <span>{outdated} outdated {outdated === 1 ? 'document set' : 'document sets'} ·{' '}
            <button type="button" className="journey2-link" disabled={regenerating} onClick={() => void regenerateOutdated()}>
              {regenerating ? 'Queuing…' : 'Regenerate'}
            </button></span>}
          {unread.length > 0 && <span>{unread.length} changed since your last visit ·{' '}
            <button type="button" className="journey2-link" onClick={() => see(unread)}>Mark all as seen</button></span>}
        </div>}

        <div className="journey2-body">
          <section id="journey-roles" className="journey2-list" aria-label={`${journeyBuckets.find(item => item.key === bucket)?.label} roles`}>
            {list.loading ? <JourneyListSkeleton />
              : list.error && !page ? <div className="journey2-empty-list">
                <p>Your Journey could not be loaded.</p>
                <button type="button" className="journey2-link" onClick={() => void list.refresh()}>Try again</button>
              </div>
                : !rows.length ? <div className="journey2-empty-list">
                  <p>{search ? `Nothing matches “${search}”.` : bucket === 'needs-you' ? 'Auto-apply is not waiting for you.' : 'Nothing here.'}</p>
                  {bucket === 'review' && !search && <a href="/discover?view=jobs">Find roles →</a>}
                </div>
                  : <ol ref={listRef} className="journey2-rows">
                    {rows.map(row => {
                      const key = rowKey(row)
                      return <JourneyListRow key={key} row={row} change={changeLabel(seen, row)} selected={key === selected} expanded={!split && key === expanded}
                        showProfile={activeProfileIds.length > 1} onToggle={toggleRow}
                        onStageSaved={onStageSaved} onRefreshList={() => void list.refresh()} onError={setError} />
                    })}
                  </ol>}
            {page && total > PAGE_SIZE && <footer className="journey2-pager">
              <button type="button" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>← Newer</button>
              <span>{offset + 1}–{Math.min(total, offset + rows.length)} of {total}</span>
              <button type="button" disabled={offset + rows.length >= total} onClick={() => setOffset(offset + PAGE_SIZE)}>Older →</button>
            </footer>}
          </section>
          {split && <aside className="journey2-preview" aria-label="Selected job">
            {selectedRow ? <JobPreview key={rowKey(selectedRow)} row={selectedRow} onRefreshList={() => void list.refresh()} />
              : <p className="journey2-preview-empty">{rows.length ? 'Select a role.' : ''}</p>}
          </aside>}
        </div>
      </>}
    </main>
  </div>
}

const rowElement = (list: HTMLElement | null, key: string) =>
  list?.querySelector<HTMLElement>(`[data-row="${CSS.escape(key)}"]`) ?? null

function scrollAnchor(list: HTMLElement | null, selected: string | null) {
  if (!list) return null
  const visible = (element: HTMLElement) => {
    const rect = element.getBoundingClientRect()
    return rect.bottom > 0 && rect.top < window.innerHeight
  }
  const chosen = selected ? rowElement(list, selected) : null
  const element = chosen && visible(chosen) ? chosen
    : Array.from(list.querySelectorAll<HTMLElement>('[data-row]')).find(row => row.getBoundingClientRect().bottom > 0)
  const row = element?.dataset.row
  return element && row ? { row, top: Math.round(element.getBoundingClientRect().top) } : null
}

function restoreScroll(listRef: React.RefObject<HTMLElement | null>, view: JourneyViewState, done: () => void) {
  let frames = 0
  let frame = 0
  let stopped = false
  const stop = () => {
    if (stopped) return
    stopped = true
    cancelAnimationFrame(frame)
    for (const type of inputs) window.removeEventListener(type, stop)
    done()
  }
  const inputs = ['wheel', 'touchstart', 'keydown', 'pointerdown'] as const
  for (const type of inputs) window.addEventListener(type, stop, { passive: true })
  const apply = () => {
    const element = view.anchor ? rowElement(listRef.current, view.anchor.row) : null
    if (element) window.scrollBy(0, element.getBoundingClientRect().top - view.anchor!.top)
    else window.scrollTo(0, view.scrollY)
    if (++frames >= 30) stop()
    else frame = requestAnimationFrame(apply)
  }
  frame = requestAnimationFrame(apply)
  return stop
}

const GUIDE_KEY = 'radius:journey-guide-open'
const flow = [
  { label: 'To review', text: 'Radius found it for you' },
  { label: 'To apply', text: 'you want to apply' },
  { label: 'Applied', text: 'sent, waiting to hear back' },
  { label: 'Interview', text: 'they want to talk' },
  { label: 'Offer', text: 'you got an offer' },
]

function StageGuide() {
  return <>
    <section id="journey-guide" className="journey2-guide" aria-label="How stages work">
      <ol className="journey2-flow">
        {flow.map(step => <li key={step.label}><strong>{step.label}</strong><span>{step.text}</span></li>)}
      </ol>
      <p className="journey2-guide-ended"><strong>Ended:</strong> Rejected (they said no) and Not interested (you dismissed it) go to Archive,
        together with postings that were taken down.</p>
      <div className="journey2-guide-auto">
        <h3>Radius only moves a job by itself when</h3>
        <ul>
          <li>a new job matches your profile → <strong>To review</strong> (and it leaves again if it stops matching before you touch it)</li>
          <li>auto-apply sends an application → <strong>Applied</strong></li>
          <li>auto-apply needs your approval, manual intervention, or an email bounces → <strong>To review</strong></li>
          <li>an employer email is recognised as an interview invitation or a rejection → <strong>Interview</strong> or <strong>Rejected</strong></li>
          <li>you import your applications sheet → the stage from the sheet</li>
          <li>the posting is taken down → <strong>Archive</strong>, or <strong>Rejected</strong> if you had applied; it comes back if the posting does</li>
        </ul>
        <p>Everything else changes only when you pick a stage. Each job shows why it is where it is.</p>
      </div>
    </section>
  </>
}

function Signals({ row }: { row: JourneyRow }) {
  const docs = row.documents
  const auto = autoApplyLabel(row.auto_application)
  const history = row.employer_history
  return <span className="journey2-signals">
    {docs && docs.state !== 'none' && <span className={`journey2-signal tone-${documentCopy[docs.state].tone}`}
      title={docs.error ?? undefined}>{documentLabel(docs)}</span>}
    {auto && <span className={`journey2-signal ${row.auto_application?.needs_you ? 'tone-warn' : 'tone-muted'}`}>{auto}</span>}
    {history && <span className="journey2-signal tone-muted" title={`Last application at ${history.employer}: ${history.title}`}>
      Applied here {relativeDate(history.last_applied_at)}
    </span>}
  </span>
}

function MailBadge({ row }: { row: JourneyRow }) {
  const meta = mailBadgeMeta(row.emails)
  if (!meta) return null
  const classes = [
    'journey2-mail-badge',
    meta.kind === 'interview' ? 'is-interview' : '',
    meta.kind === 'rejection' ? 'is-rejection' : '',
    meta.hasSuggestion ? 'is-suggested' : '',
  ].filter(Boolean).join(' ')
  return <a
    className={classes}
    href={`${jobHref(row)}#job-emails-heading`}
    title={meta.title}
    aria-label={meta.ariaLabel}
    onClick={event => event.stopPropagation()}
  >
    <svg viewBox="0 0 16 16" width="13" height="13" aria-hidden="true" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round">
      <rect x="1.75" y="3.25" width="12.5" height="9.5" rx="1.75" />
      <path d="M2.5 4.25 8 8.5l5.5-4.25" />
    </svg>
    <span>{meta.count}</span>
  </a>
}

function JourneyListRow({ row, change, selected, expanded, showProfile, onToggle, onStageSaved, onRefreshList, onError }: {
  row: JourneyRow
  change: string | null
  selected: boolean
  expanded: boolean
  showProfile: boolean
  onToggle: (row: JourneyRow) => void
  onStageSaved: (row: JourneyRow, application: Application) => void
  onRefreshList: () => void
  onError: (message: string) => void
}) {
  const key = rowKey(row)
  const closed = !row.is_active || row.expired
  const canDismiss = row.application.status !== 'not_interested'
  const swipe = useSwipeDismiss({
    enabled: canDismiss,
    onDismiss: async () => {
      try {
        onStageSaved(row, await saveStage(row.profile_id, row.id, 'not_interested'))
        return true
      } catch (reason) {
        onError(reason instanceof Error ? reason.message : 'Could not dismiss this role.')
        return false
      }
    },
  })
  const offset = swipe.offset

  return <li data-row={key} className={`journey2-row${selected ? ' is-selected' : ''}${expanded ? ' is-expanded' : ''}${closed ? ' is-closed' : ''}${offset ? ' is-swiping' : ''}${change ? ' is-unread' : ''}`}>
    {offset < 0 && <span className={`journey2-swipe-cue${swipe.armed ? ' is-armed' : ''}`} aria-hidden="true">Not interested</span>}
    <div className="journey2-row-line" style={swipe.style} {...swipe.handlers}>
      <button type="button" className="journey-row-main" aria-expanded={expanded}
        onClick={() => onToggle(row)} onMouseEnter={() => prefetchJob(row)} onFocus={() => prefetchJob(row)}>
        <MatchScore match={row.profile_match} />
        <span className="journey2-row-text">
          <span className="journey2-row-title">
            {change && <span className="journey2-unread-dot" aria-hidden="true" />}{row.title}
          </span>
          <span className="journey2-row-meta">
            {[row.company_name, row.location_text, showProfile ? row.profile_name : null, closed ? 'Posting closed' : null]
              .filter(Boolean).join(' · ')}
          </span>
        </span>
        {change && <span className="journey2-change">{change}</span>}
        <Signals row={row} />
      </button>
      <span className="journey2-row-status">
        <StageSelect profileId={row.profile_id} jobId={row.id} status={row.application.status} compact
          onSaved={application => onStageSaved(row, application)} onError={onError} />
        <MailBadge row={row} />
      </span>
      <time className="journey2-row-date" dateTime={rowUpdatedAt(row)}>{relativeDate(rowUpdatedAt(row))}</time>
    </div>
    {expanded && <RowDetail row={row} onApplied={application => onStageSaved(row, application)} onRefreshList={onRefreshList} />}
  </li>
}

const AUTO_STAGE_REASONS = new Set(['posting_closed', 'email', 'auto_apply', 'import'])

function RowDetail({ row, onApplied, onRefreshList }: {
  row: JourneyRow
  onApplied: (application: Application) => void
  onRefreshList: () => void
}) {
  const url = jobDetailUrl(API, row.id, row.profile_id)
  const detail = useCached(url, () => getJson<Job>(url), { maxAgeMs: 30_000 })
  const [fullDescription, setFullDescription] = useState(false)
  const job = detail.data
  const docs = job?.documents ?? row.documents
  const reason = job?.stage_reason ?? row.stage_reason
  const autoReason = reason && AUTO_STAGE_REASONS.has(reason.by)
    ? stageReasonText(reason, row.application.status)
    : null

  const baseApplyHref = applicationStartLink(row.id, row.profile_id)
  const recommendedTab = recommendedSubmissionTab({
    documents: docs,
    autoApplicationChannel: job?.auto_application?.channel ?? row.auto_application?.channel,
    rawMetadata: job?.raw_metadata,
    description: job?.description,
    hasPostingUrl: Boolean(row.url),
  })
  const docsReady = hasReadyDocuments(docs)
  const primaryApplyHref = withApplyTab(baseApplyHref, recommendedTab)
  const editDocsHref = withApplyTab(baseApplyHref, 'cv')

  return <div className="journey2-detail">
    <div className="journey2-detail-desc">
      <div className={`journey2-description${fullDescription ? ' is-full' : ''}`}>
        {job?.description
          ? <JobDescription blocks={job.description_blocks} text={job.description} />
          : <p className="journey2-detail-muted">{detail.loading ? 'Loading description…' : 'No description stored for this posting.'}</p>}
      </div>
      {job?.description && <button type="button" className="journey2-desc-toggle"
        onClick={() => setFullDescription(value => !value)}>
        {fullDescription ? 'Show less' : 'Read full description'}
      </button>}
    </div>

    {(autoReason || row.employer_history) && (
      <div className="journey2-detail-meta">
        {autoReason && <p className="journey2-detail-line">
          {autoReason}{reason?.at ? ` · ${relativeDate(reason.at)}` : ''}
        </p>}
        {row.employer_history && <p className="journey2-detail-line">
          <strong>Applied here</strong> {relativeDate(row.employer_history.last_applied_at)} for{' '}
          <a href={`/jobs/${row.employer_history.job_id}?profile_id=${row.profile_id}&from=applications`}>{row.employer_history.title}</a>
          {row.employer_history.applied_count > 1 && ` (${row.employer_history.applied_count}×)`}
        </p>}
      </div>
    )}

    {row.auto_application?.needs_you && (
      <AutoApplicationPreview ledgerId={row.auto_application.id} compactHeader onChanged={onRefreshList} />
    )}

    <div className="journey2-detail-footer">
      <DocumentsPanel
        compact
        profileId={row.profile_id}
        jobId={row.id}
        documents={docs}
        jobOpen={row.is_active && !row.expired}
        status={row.application.status}
        onApplied={onApplied}
        leadingActions={<>
          <a className="journey2-button is-primary" href={primaryApplyHref}>
            {recommendedTab === 'email' ? 'Review & send email' : recommendedTab === 'apply' ? 'Apply now' : 'Apply in Radius'}
          </a>
          {docsReady && <a className="journey2-button" href={editDocsHref}>Edit documents</a>}
          {row.url && <a className="journey2-button" href={row.url} target="_blank" rel="noreferrer">Original post ↗</a>}
          <a className="journey2-button" href={jobHref(row)}>Open job</a>
        </>}
      />
    </div>
  </div>
}

function JobPreview({ row, onRefreshList }: { row: JourneyRow; onRefreshList: () => void }) {
  const url = jobDetailUrl(API, row.id, row.profile_id)
  const detail = useCached(url, () => getJson<Job>(url), { maxAgeMs: 30_000 })
  if (detail.loading) return <div className="journey2-preview-loading"><SkeletonLine width="60%" height={22} /><SkeletonLine width="40%" height={14} /></div>
  if (!detail.data) return <p className="journey2-preview-empty">{detail.error?.message ?? 'Could not load this job.'}
    {' '}<button type="button" className="journey2-link" onClick={() => void detail.refresh()}>Try again</button></p>
  return <div className="journey2-preview-scroll">
    <p className="journey2-preview-bar"><a href={jobHref(row)}>Open full page</a></p>
    <JobPage job={detail.data} profileId={row.profile_id}
      onApplicationSaved={application => writeCache(url, { ...detail.data!, application })}
      onEmailUpdated={async () => {
        await detail.refresh()
        onRefreshList()
      }} />
  </div>
}

function JourneyListSkeleton() {
  return <ol className="journey2-rows" aria-busy="true" aria-label="Loading roles">
    {Array.from({ length: 6 }, (_, index) => <li key={index} className="journey2-row is-skeleton">
      <div className="journey2-row-line"><SkeletonLine width="55%" height={14} /><SkeletonLine width="25%" height={12} /></div>
    </li>)}
  </ol>
}
