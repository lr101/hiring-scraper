import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import Inspector from './Inspector'
import QueueRow, { type InspectorDocTab } from './QueueRow'
import {
  BLOCKER_GUIDANCE,
  BLOCKER_LABELS,
  RECHECKABLE_BLOCKERS,
  groupNeedsYouItems,
  pickNextSelection,
  resolveSelectedId,
  type AutoApplicationItem,
  type AutoApplyMode,
  type LanesSummary,
  type RecheckScan,
  type StaleSummary,
  type WorkspaceLane,
} from './workspaceModel'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type PendingUndo = {
  id: number
  title: string
  resolution: 'sent' | 'skipped'
  timerId: number
}

type Props = {
  lane: WorkspaceLane
  selectedId: number | null
  settingsMode: AutoApplyMode
  settingsEnabled: boolean
  liveAllowed: boolean
  breakerPaused: boolean
  requireApproval: boolean
  dryRunDoneCount: number
  totalLedger: number
  onLaneChange: (lane: WorkspaceLane, selectedId?: number | null) => void
  onSelectId: (id: number | null, options?: { replace?: boolean }) => void
  onCloseInspector: () => void
  onOpenSettings: () => void
  onDataMutated: () => Promise<void>
  onRerunDryRun: () => Promise<void>
  rerunningDryRun: boolean
  rerunMessage: string
}

const LANE_TABS: Array<{ key: WorkspaceLane; label: string }> = [
  { key: 'needs_you', label: 'Needs you' },
  { key: 'in_progress', label: 'In progress' },
  { key: 'sent', label: 'Sent' },
  { key: 'skipped', label: 'Not auto-applied' },
  { key: 'dry_run', label: 'Dry run' },
]

function isTypingTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable
}

export default function Workspace({
  lane,
  selectedId,
  settingsMode,
  settingsEnabled,
  liveAllowed,
  breakerPaused,
  requireApproval,
  dryRunDoneCount,
  totalLedger,
  onLaneChange,
  onSelectId,
  onCloseInspector,
  onOpenSettings,
  onDataMutated,
  onRerunDryRun,
  rerunningDryRun,
  rerunMessage,
}: Props) {
  const [items, setItems] = useState<AutoApplicationItem[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(0)
  const [blocker, setBlocker] = useState('')
  const [lanes, setLanes] = useState<LanesSummary | null>(null)
  const [blockers, setBlockers] = useState<Record<string, number>>({})
  const [recheck, setRecheck] = useState<RecheckScan | null>(null)
  const [staleSummary, setStaleSummary] = useState<StaleSummary | null>(null)
  const [activeMode, setActiveMode] = useState<AutoApplyMode>(settingsMode)
  const [loading, setLoading] = useState(true)
  const [listError, setListError] = useState('')
  const [actionError, setActionError] = useState('')
  const [actionNotice, setActionNotice] = useState('')
  const [reloadKey, setReloadKey] = useState(0)
  const [docTab, setDocTab] = useState<InspectorDocTab>('cv')
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [approveArmedId, setApproveArmedId] = useState<number | null>(null)
  const [confirmRecheckLive, setConfirmRecheckLive] = useState(false)
  const [startingRecheck, setStartingRecheck] = useState(false)
  const [confirmRegenerateLive, setConfirmRegenerateLive] = useState(false)
  const [regeneratingStale, setRegeneratingStale] = useState(false)
  const [clearedCount, setClearedCount] = useState(0)
  const [showShortcuts, setShowShortcuts] = useState(false)
  const [pendingUndo, setPendingUndo] = useState<PendingUndo | null>(null)
  const [hiddenIds, setHiddenIds] = useState<Set<number>>(() => new Set())
  const pendingUndoRef = useRef<PendingUndo | null>(null)
  const armTimerRef = useRef<number | null>(null)
  const savedQueueScrollYRef = useRef<number | null>(null)
  const prevSelectedIdRef = useRef<number | null>(selectedId)
  const pageSize = 40
  const mobileInspectorOpen = selectedId !== null

  useEffect(() => {
    pendingUndoRef.current = pendingUndo
  }, [pendingUndo])

  const reload = useCallback(() => setReloadKey(prev => prev + 1), [])

  const visibleItems = useMemo(
    () => items.filter(item => !hiddenIds.has(item.id)),
    [items, hiddenIds],
  )

  const resolvedSelectedId = useMemo(
    () => resolveSelectedId(visibleItems, selectedId),
    [visibleItems, selectedId],
  )

  const selectedItem = useMemo(
    () => visibleItems.find(item => item.id === resolvedSelectedId) ?? null,
    [visibleItems, resolvedSelectedId],
  )

  useEffect(() => {
    if (selectedId !== null && resolvedSelectedId !== selectedId && !loading) {
      onSelectId(resolvedSelectedId, { replace: true })
    }
  }, [resolvedSelectedId, selectedId, loading, onSelectId])

  useEffect(() => {
    const prev = prevSelectedIdRef.current
    prevSelectedIdRef.current = selectedId
    if (typeof window === 'undefined' || !window.matchMedia?.('(max-width: 760px)').matches) return
    if (prev === null && selectedId !== null) {
      window.scrollTo({ top: 0, behavior: 'auto' })
    } else if (prev !== null && selectedId === null && savedQueueScrollYRef.current !== null) {
      const scrollY = savedQueueScrollYRef.current
      savedQueueScrollYRef.current = null
      window.requestAnimationFrame(() => window.scrollTo({ top: scrollY, behavior: 'auto' }))
    }
  }, [selectedId])

  useEffect(() => {
    setPage(0)
    setBlocker('')
    setConfirmRecheckLive(false)
    setConfirmRegenerateLive(false)
    savedQueueScrollYRef.current = null
  }, [lane])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    const params = new URLSearchParams({
      lane,
      offset: String(page * pageSize),
      limit: String(pageSize),
    })
    if (lane === 'needs_you' && blocker) {
      params.set('blocker', blocker)
    }
    fetch(`${API}/api/v1/auto-apply/applications?${params.toString()}`, {
      cache: 'no-store',
      signal: controller.signal,
    })
      .then(response => {
        if (!response.ok) throw new Error()
        return response.json() as Promise<{
          items: AutoApplicationItem[]
          total: number
          lanes?: LanesSummary
          blockers?: Record<string, number>
          recheck?: RecheckScan | null
          stale?: StaleSummary | null
          active_mode?: AutoApplyMode
        }>
      })
      .then(data => {
        if (controller.signal.aborted) return
        setListError('')
        if (data.lanes) setLanes(data.lanes)
        if (data.active_mode) setActiveMode(data.active_mode)
        setBlockers(data.blockers ?? {})
        setRecheck(data.recheck ?? null)
        setStaleSummary(data.stale ?? null)
        if (lane === 'needs_you' && blocker && !(data.blockers ?? {})[blocker]) {
          setBlocker('')
        }
        if (page > 0 && data.total <= page * pageSize) {
          setPage(0)
        }
        setItems(data.items ?? [])
        setTotal(data.total ?? 0)
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setListError('Could not load applications. Try refreshing.')
          setItems([])
          setTotal(0)
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [lane, page, blocker, reloadKey])

  useEffect(() => {
    if (!recheck?.running) return
    const timer = window.setInterval(() => {
      reload()
      void onDataMutated()
    }, 8000)
    return () => window.clearInterval(timer)
  }, [recheck?.running, reload, onDataMutated])

  const commitResolve = useCallback(async (
    id: number,
    resolution: 'sent' | 'skipped',
    confirmNotSent = false,
  ) => {
    setActionError('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/applications/${id}/resolve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resolution, confirm_not_sent: confirmNotSent }),
      })
      if (!response.ok) {
        const err = (await response.json().catch(() => ({}))) as { detail?: string }
        setHiddenIds(prev => {
          const next = new Set(prev)
          next.delete(id)
          return next
        })
        setActionError(err.detail || 'Could not update this application.')
        return
      }
      setClearedCount(prev => prev + 1)
      setHiddenIds(prev => {
        const next = new Set(prev)
        next.delete(id)
        return next
      })
      reload()
      await onDataMutated()
    } catch {
      setHiddenIds(prev => {
        const next = new Set(prev)
        next.delete(id)
        return next
      })
      setActionError('Network error while updating this application.')
    }
  }, [reload, onDataMutated])

  const flushPendingUndo = useCallback(() => {
    const current = pendingUndoRef.current
    if (!current) return
    window.clearTimeout(current.timerId)
    pendingUndoRef.current = null
    setPendingUndo(null)
    void commitResolve(current.id, current.resolution, false)
  }, [commitResolve])

  useEffect(() => {
    return () => {
      if (armTimerRef.current != null) window.clearTimeout(armTimerRef.current)
      if (pendingUndoRef.current) {
        const current = pendingUndoRef.current
        window.clearTimeout(current.timerId)
        void fetch(`${API}/api/v1/auto-apply/applications/${current.id}/resolve`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ resolution: current.resolution, confirm_not_sent: false }),
          keepalive: true,
        })
      }
    }
  }, [])

  const scheduleUndoableResolve = useCallback((item: AutoApplicationItem, resolution: 'sent' | 'skipped') => {
    flushPendingUndo()
    setActionError('')
    setActionNotice('')
    const nextId = pickNextSelection(visibleItems, item.id)
    setHiddenIds(prev => new Set(prev).add(item.id))
    onSelectId(nextId, { replace: true })
    const timerId = window.setTimeout(() => {
      pendingUndoRef.current = null
      setPendingUndo(null)
      void commitResolve(item.id, resolution, false)
    }, 5000)
    const entry: PendingUndo = {
      id: item.id,
      title: item.job_title || `Job #${item.job_id ?? item.id}`,
      resolution,
      timerId,
    }
    pendingUndoRef.current = entry
    setPendingUndo(entry)
  }, [flushPendingUndo, visibleItems, onSelectId, commitResolve])

  const cancelPendingUndo = useCallback(() => {
    const current = pendingUndoRef.current
    if (!current) return
    window.clearTimeout(current.timerId)
    pendingUndoRef.current = null
    setPendingUndo(null)
    setHiddenIds(prev => {
      const next = new Set(prev)
      next.delete(current.id)
      return next
    })
    onSelectId(current.id)
  }, [onSelectId])

  const handleApprove = useCallback(async (item: AutoApplicationItem) => {
    flushPendingUndo()
    setApproveArmedId(null)
    setBusyAction('approve')
    setActionError('')
    setActionNotice('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/applications/${item.id}/approve`, { method: 'POST' })
      if (!response.ok) {
        const err = (await response.json().catch(() => ({}))) as { detail?: string }
        setActionError(err.detail || 'Could not approve this application.')
        return
      }
      const nextId = pickNextSelection(visibleItems, item.id)
      setClearedCount(prev => prev + 1)
      setActionNotice(`Approved ${item.job_title || 'application'} for sending.`)
      onSelectId(nextId, { replace: true })
      reload()
      await onDataMutated()
    } finally {
      setBusyAction(null)
    }
  }, [flushPendingUndo, visibleItems, onSelectId, reload, onDataMutated])

  const handleConfirmNotSent = useCallback(async (item: AutoApplicationItem) => {
    flushPendingUndo()
    setBusyAction('not_sent')
    setActionError('')
    try {
      const nextId = pickNextSelection(visibleItems, item.id)
      await commitResolve(item.id, 'skipped', true)
      onSelectId(nextId, { replace: true })
    } finally {
      setBusyAction(null)
    }
  }, [flushPendingUndo, visibleItems, commitResolve, onSelectId])

  const handleRecheckSingle = useCallback(async (item: AutoApplicationItem) => {
    flushPendingUndo()
    setBusyAction('recheck')
    setActionError('')
    setActionNotice('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/applications/${item.id}/recheck`, { method: 'POST' })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        setActionError(typeof data?.detail === 'string' ? data.detail : 'Could not re-check this application.')
        return
      }
      const nextId = pickNextSelection(visibleItems, item.id)
      setActionNotice(`Queued ${item.job_title || 'application'} for fresh eligibility & document checks.`)
      onSelectId(nextId, { replace: true })
      reload()
      await onDataMutated()
    } finally {
      setBusyAction(null)
    }
  }, [flushPendingUndo, visibleItems, onSelectId, reload, onDataMutated])

  const handleRerender = useCallback(async (item: AutoApplicationItem) => {
    flushPendingUndo()
    setBusyAction('rerender')
    setActionError('')
    setActionNotice('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/applications/${item.id}/rerender`, { method: 'POST' })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        setActionError(typeof data?.detail === 'string' ? data.detail : 'Could not re-render PDFs.')
        return
      }
      const nextId = pickNextSelection(visibleItems, item.id)
      setActionNotice(`Queued fresh PDF render for ${item.job_title || 'application'}.`)
      onSelectId(nextId, { replace: true })
      reload()
      await onDataMutated()
    } finally {
      setBusyAction(null)
    }
  }, [flushPendingUndo, visibleItems, onSelectId, reload, onDataMutated])

  const handleRegenerateSingle = useCallback(async (item: AutoApplicationItem) => {
    flushPendingUndo()
    setBusyAction('regenerate')
    setActionError('')
    setActionNotice('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/applications/${item.id}/regenerate`, { method: 'POST' })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        setActionError(typeof data?.detail === 'string' ? data.detail : 'Could not queue document regeneration.')
        return
      }
      const nextId = pickNextSelection(visibleItems, item.id)
      setActionNotice(`Queued ${item.job_title || 'application'} to regenerate documents from your updated profile.`)
      onSelectId(nextId, { replace: true })
      reload()
      await onDataMutated()
    } finally {
      setBusyAction(null)
    }
  }, [flushPendingUndo, visibleItems, onSelectId, reload, onDataMutated])

  const handleRegenerateStale = useCallback(async () => {
    const targetMode: AutoApplyMode = lane === 'dry_run' ? 'dry_run' : activeMode
    if (targetMode === 'live' && !requireApproval && !confirmRegenerateLive) {
      setConfirmRegenerateLive(true)
      return
    }
    setConfirmRegenerateLive(false)
    setRegeneratingStale(true)
    setActionError('')
    setActionNotice('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/regenerate-stale`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode: targetMode }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        setActionError(typeof data?.detail === 'string' ? data.detail : 'Could not regenerate outdated applications.')
        return
      }
      const queued = Number(data?.queued ?? 0)
      const skippedHandEdited = Number(data?.skipped_hand_edited ?? 0)
      const remaining = Number(data?.remaining ?? 0)
      const extras: string[] = []
      if (skippedHandEdited > 0) {
        extras.push(`${skippedHandEdited} hand-edited kept`)
      }
      if (remaining > 0) {
        extras.push(`${remaining} remaining`)
      }
      const suffix = extras.length > 0 ? ` (${extras.join(', ')})` : ''
      setActionNotice(
        queued > 0
          ? `Queued ${queued} ${queued === 1 ? 'application' : 'applications'} to regenerate documents from your updated profile${suffix}.`
          : `No eligible outdated applications to regenerate${suffix}.`,
      )
      reload()
      await onDataMutated()
    } finally {
      setRegeneratingStale(false)
    }
  }, [lane, activeMode, requireApproval, confirmRegenerateLive, reload, onDataMutated])

  const handleBatchRecheck = useCallback(async () => {
    const targetMode: AutoApplyMode = lane === 'dry_run' ? 'dry_run' : activeMode
    if (targetMode === 'live' && !confirmRecheckLive) {
      setConfirmRecheckLive(true)
      return
    }
    setConfirmRecheckLive(false)
    setStartingRecheck(true)
    setActionError('')
    setActionNotice('')
    try {
      const selectedBlockers = blocker && RECHECKABLE_BLOCKERS.has(blocker) ? [blocker] : undefined
      const response = await fetch(`${API}/api/v1/auto-apply/recheck-manual`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(selectedBlockers ? { mode: targetMode, blockers: selectedBlockers } : { mode: targetMode }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        setActionError(typeof data?.detail === 'string' ? data.detail : 'Could not start re-evaluation.')
        return
      }
      setRecheck(data)
      setActionNotice(
        selectedBlockers
          ? `Re-evaluating "${BLOCKER_LABELS[selectedBlockers[0]] ?? selectedBlockers[0]}" applications in the background.`
          : 'Re-evaluating manual applications in the background.',
      )
      reload()
    } finally {
      setStartingRecheck(false)
    }
  }, [lane, activeMode, confirmRecheckLive, blocker, reload])

  const selectedIndex = useMemo(
    () => visibleItems.findIndex(item => item.id === resolvedSelectedId),
    [visibleItems, resolvedSelectedId],
  )

  const handleRowSelect = useCallback((id: number, preferredTab?: InspectorDocTab) => {
    setApproveArmedId(null)
    if (preferredTab) setDocTab(preferredTab)
    if (selectedId === null && typeof window !== 'undefined' && window.matchMedia?.('(max-width: 760px)').matches) {
      savedQueueScrollYRef.current = window.scrollY
    }
    onSelectId(id)
  }, [onSelectId, selectedId])

  useEffect(() => {
    function onKeyDown(event: KeyboardEvent) {
      if (event.metaKey || event.ctrlKey || event.altKey || isTypingTarget(event.target)) return
      if (event.key === '?') {
        event.preventDefault()
        setShowShortcuts(prev => !prev)
        return
      }
      if (event.key === 'Escape' && showShortcuts) {
        setShowShortcuts(false)
        return
      }
      if (visibleItems.length === 0) return

      if (event.key === 'j' || event.key === 'ArrowDown') {
        event.preventDefault()
        const nextIdx = Math.min(visibleItems.length - 1, Math.max(0, selectedIndex + 1))
        setApproveArmedId(null)
        onSelectId(visibleItems[nextIdx].id, { replace: true })
        return
      }
      if (event.key === 'k' || event.key === 'ArrowUp') {
        event.preventDefault()
        const prevIdx = Math.max(0, selectedIndex - 1)
        setApproveArmedId(null)
        onSelectId(visibleItems[prevIdx].id, { replace: true })
        return
      }
      if (!selectedItem) return

      if (event.key === '1') {
        event.preventDefault()
        setDocTab('cv')
      } else if (event.key === '2') {
        event.preventDefault()
        setDocTab('letter')
      } else if (event.key === '3' && selectedItem.channel === 'email') {
        event.preventDefault()
        setDocTab('email')
      } else if (event.key === 'o') {
        const href = selectedItem.apply_url
        if (href) {
          event.preventDefault()
          window.open(href, '_blank', 'noopener,noreferrer')
        }
      } else if (event.key === 'a' && selectedItem.state === 'awaiting_approval' && !selectedItem.stale_inputs && busyAction === null) {
        event.preventDefault()
        if (approveArmedId === selectedItem.id) {
          if (armTimerRef.current != null) window.clearTimeout(armTimerRef.current)
          void handleApprove(selectedItem)
        } else {
          setApproveArmedId(selectedItem.id)
          if (armTimerRef.current != null) window.clearTimeout(armTimerRef.current)
          armTimerRef.current = window.setTimeout(() => setApproveArmedId(null), 4000)
        }
      } else if (event.key === 's' && (selectedItem.state === 'awaiting_approval' || (selectedItem.state === 'needs_manual' && !selectedItem.send_attempted))) {
        event.preventDefault()
        scheduleUndoableResolve(selectedItem, 'skipped')
      } else if (event.key === 'm' && (selectedItem.state === 'needs_manual' || selectedItem.state === 'uncertain')) {
        event.preventDefault()
        scheduleUndoableResolve(selectedItem, 'sent')
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [
    visibleItems,
    selectedIndex,
    selectedItem,
    showShortcuts,
    busyAction,
    approveArmedId,
    onSelectId,
    handleApprove,
    scheduleUndoableResolve,
  ])

  const needsYouGroups = useMemo(
    () => (lane === 'needs_you' && !blocker ? groupNeedsYouItems(visibleItems) : null),
    [lane, blocker, visibleItems],
  )

  const sortedBlockers = useMemo(
    () => Object.entries(blockers).filter(([, count]) => count > 0).sort((a, b) => b[1] - a[1]),
    [blockers],
  )

  const targetRecheckMode: AutoApplyMode = lane === 'dry_run' ? 'dry_run' : activeMode
  const recheckDisabledReason =
    targetRecheckMode !== settingsMode
      ? 'Only the active mode can be re-evaluated.'
      : !settingsEnabled
        ? 'Enable auto-apply to re-evaluate applications.'
        : targetRecheckMode === 'live' && (!liveAllowed || breakerPaused)
          ? 'Live sending is locked or paused.'
          : blocker && !RECHECKABLE_BLOCKERS.has(blocker)
            ? 'This reason requires manual review on the employer portal.'
            : ''

  const regenerateDisabledReason =
    targetRecheckMode !== settingsMode
      ? 'Switch auto-apply to this mode before regenerating.'
      : !settingsEnabled
        ? 'Enable auto-apply to regenerate outdated applications.'
        : targetRecheckMode === 'live' && (!liveAllowed || breakerPaused)
          ? 'Live sending is locked or paused.'
          : ''

  const staleCount = staleSummary?.count ?? 0
  const staleHandEdited = staleSummary?.hand_edited ?? 0
  const showStaleBanner =
    (lane === 'needs_you' || lane === 'in_progress' || lane === 'dry_run') &&
    (staleCount > 0 || staleHandEdited > 0)

  const showBlockerStrip =
    (lane === 'needs_you' && sortedBlockers.length > 0) ||
    (lane === 'dry_run' && sortedBlockers.length > 0)

  const laneCount = (key: WorkspaceLane): number => {
    if (!lanes) return 0
    return lanes[key] ?? 0
  }

  const offset = page * pageSize

  return (
    <section className={`aa-workspace-shell${mobileInspectorOpen ? ' is-mobile-inspecting' : ''}`} aria-label="Auto-apply triage workspace">
      {!settingsEnabled && totalLedger === 0 && (
        <div className="auto-apply-onboarding">
          <div>
            <h3>Start safely in three steps</h3>
            <ol>
              <li>Link your manual tracking sheet and mailbox under <strong>Configuration</strong> so Radius never duplicates an application.</li>
              <li>Enable auto-apply in <strong>Dry run</strong> to inspect tailored emails and PDFs before contacting any employer.</li>
              <li>Switch to <strong>Live</strong> with <strong>Approval before sending</strong> on to review each application in one click.</li>
            </ol>
          </div>
          <button type="button" className="auto-apply-primary-btn" onClick={onOpenSettings}>
            Configure auto-apply
          </button>
        </div>
      )}

      <div className="aa-lane-toolbar">
        <div className="aa-lane-tabs" role="tablist" aria-label="Application lanes">
          {LANE_TABS.map(tab => {
            const count = laneCount(tab.key)
            const muted = tab.key === 'dry_run' && settingsMode === 'live'
            return (
              <button
                key={tab.key}
                type="button"
                role="tab"
                aria-selected={lane === tab.key}
                className={`aa-lane-tab${lane === tab.key ? ' active' : ''}${muted ? ' is-muted' : ''}`}
                onClick={() => onLaneChange(tab.key, null)}
              >
                <span>{tab.label}</span>
                <span className={`aa-lane-count${tab.key === 'needs_you' && count > 0 ? ' is-attention' : ''}`}>
                  {count}
                </span>
              </button>
            )
          })}
        </div>

        <div className="aa-toolbar-right">
          {clearedCount > 0 && (
            <span className="aa-progress-pill" role="status">
              {clearedCount} cleared
            </span>
          )}
          {dryRunDoneCount > 0 && (
            <button
              type="button"
              className="aa-btn-secondary"
              disabled={rerunningDryRun || !settingsEnabled || settingsMode !== 'live' || !liveAllowed || breakerPaused}
              onClick={() => void onRerunDryRun()}
            >
              {rerunningDryRun ? 'Queuing…' : `Rerun dry-run (${dryRunDoneCount})`}
            </button>
          )}
          <button
            type="button"
            className="aa-ghost-btn"
            disabled={loading}
            onClick={() => {
              reload()
              void onDataMutated()
            }}
          >
            {loading ? 'Refreshing…' : 'Refresh'}
          </button>
          <button
            type="button"
            className="aa-ghost-btn aa-kbd-btn"
            aria-expanded={showShortcuts}
            title="Keyboard shortcuts (?)"
            onClick={() => setShowShortcuts(prev => !prev)}
          >
            ?
          </button>
        </div>
      </div>

      {showShortcuts && (
        <div className="aa-shortcuts-bar" role="note" aria-label="Keyboard shortcuts">
          <span><kbd>j</kbd>/<kbd>k</kbd> or <kbd>↓</kbd>/<kbd>↑</kbd> move</span>
          <span><kbd>1</kbd> CV · <kbd>2</kbd> Letter · <kbd>3</kbd> Email</span>
          <span><kbd>a</kbd> <kbd>a</kbd> approve &amp; send</span>
          <span><kbd>o</kbd> open apply link</span>
          <span><kbd>m</kbd> mark sent (5s undo)</span>
          <span><kbd>s</kbd> skip (5s undo)</span>
        </div>
      )}

      {rerunMessage && <p className="settings-note aa-inline-status" role="status">{rerunMessage}</p>}
      {actionNotice && <p className="settings-saved aa-inline-status" role="status">{actionNotice}</p>}
      {actionError && <p className="settings-error aa-inline-status" role="alert">{actionError}</p>}
      {listError && <p className="settings-error aa-inline-status" role="alert">{listError}</p>}

      {showStaleBanner && (
        <div className="aa-stale-banner" role="status" aria-label="Outdated prepared applications">
          <div className="aa-stale-copy">
            <strong>Profile changed</strong>
            <span>
              {staleCount > 0
                ? `${staleCount} prepared ${staleCount === 1 ? 'application has' : 'applications have'} outdated documents.`
                : 'Prepared applications have outdated documents.'}
              {staleHandEdited > 0 && ` ${staleHandEdited} hand-edited ${staleHandEdited === 1 ? 'draft is' : 'drafts are'} kept for manual review.`}
            </span>
          </div>
          {staleCount > 0 && (
            <div className="aa-stale-actions">
              {confirmRegenerateLive && (
                <button
                  type="button"
                  className="aa-ghost-btn"
                  onClick={() => setConfirmRegenerateLive(false)}
                >
                  Cancel
                </button>
              )}
              <button
                type="button"
                className="aa-btn-primary"
                disabled={regeneratingStale || Boolean(regenerateDisabledReason)}
                title={
                  regenerateDisabledReason ||
                  (targetRecheckMode === 'live' && requireApproval
                    ? 'Regenerate outdated CV and cover letters and return them to Awaiting approval.'
                    : 'Regenerate outdated CV and cover letters using your updated profile.')
                }
                onClick={() => void handleRegenerateStale()}
              >
                {regeneratingStale
                  ? 'Queuing…'
                  : confirmRegenerateLive
                    ? `Confirm live regeneration (${staleCount})`
                    : `Regenerate all (${staleCount})`}
              </button>
            </div>
          )}
        </div>
      )}

      {showBlockerStrip && (
        <div className="aa-blocker-strip" aria-label="Manual blocker filters and recovery">
          <div className="aa-blocker-pills" role="group" aria-label="Filter manual applications by reason">
            <button
              type="button"
              className={`aa-blocker-pill${!blocker ? ' active' : ''}`}
              aria-pressed={!blocker}
              onClick={() => {
                setBlocker('')
                setPage(0)
                setConfirmRecheckLive(false)
              }}
            >
              All ({lanes?.needs_you ?? total})
            </button>
            {sortedBlockers.map(([key, count]) => (
              <button
                key={key}
                type="button"
                className={`aa-blocker-pill${blocker === key ? ' active' : ''}`}
                aria-pressed={blocker === key}
                onClick={() => {
                  setBlocker(prev => (prev === key ? '' : key))
                  setPage(0)
                  setConfirmRecheckLive(false)
                }}
              >
                {BLOCKER_LABELS[key] ?? key} ({count})
              </button>
            ))}
          </div>
          <div className="aa-blocker-actions">
            {recheck?.running && recheck.mode === targetRecheckMode ? (
              <span className="aa-recheck-status" role="status">
                Re-evaluating… {recheck.checked} checked · {recheck.queued} queued
              </span>
            ) : (
              <>
                {confirmRecheckLive && (
                  <button
                    type="button"
                    className="aa-ghost-btn"
                    onClick={() => setConfirmRecheckLive(false)}
                  >
                    Cancel
                  </button>
                )}
                <button
                  type="button"
                  className="aa-btn-secondary"
                  disabled={startingRecheck || Boolean(recheckDisabledReason)}
                  title={
                    recheckDisabledReason ||
                    (requireApproval
                      ? 'Re-check eligible manual rows and move them to Awaiting approval.'
                      : 'Re-check eligible manual rows.')
                  }
                  onClick={() => void handleBatchRecheck()}
                >
                  {startingRecheck
                    ? 'Starting…'
                    : confirmRecheckLive
                      ? blocker
                        ? `Confirm re-check: ${BLOCKER_LABELS[blocker] ?? blocker}`
                        : 'Confirm live re-evaluation'
                      : blocker
                        ? `Re-check ${BLOCKER_LABELS[blocker] ?? blocker}`
                        : 'Re-check manual'}
                </button>
              </>
            )}
          </div>
          {blocker && BLOCKER_GUIDANCE[blocker] && (
            <p className="aa-blocker-guidance">{BLOCKER_GUIDANCE[blocker]}</p>
          )}
          {recheck && !recheck.running && recheck.mode === targetRecheckMode && recheck.checked > 0 && (
            <p className="aa-blocker-guidance" role="status">
              Last re-check finished: {recheck.checked} checked, {recheck.queued} queued for preparation.
            </p>
          )}
        </div>
      )}

      {visibleItems.length === 0 ? (
        <div className="aa-empty-workspace">
          {loading ? (
            <p className="settings-note">Loading applications…</p>
          ) : lane === 'needs_you' ? (
            <>
              <h3>All caught up</h3>
              <p>No applications are waiting for your approval, confirmation, or manual follow-up right now.</p>
              <div className="aa-empty-actions">
                <a href="/" className="aa-btn-primary aa-btn-link-primary">
                  View Journey &amp; weekly goal
                </a>
                {laneCount('sent') > 0 && (
                  <button type="button" className="aa-btn-secondary" onClick={() => onLaneChange('sent', null)}>
                    Review {laneCount('sent')} sent
                  </button>
                )}
              </div>
            </>
          ) : (
            <>
              <h3>Nothing in {LANE_TABS.find(t => t.key === lane)?.label ?? 'this lane'}</h3>
              <p>Applications matching this lane will appear here automatically.</p>
            </>
          )}
        </div>
      ) : (
        <div className={`aa-split${mobileInspectorOpen ? ' is-mobile-inspecting' : ''}`}>
          <aside className="aa-rail" aria-label="Application queue">
            <div role="listbox" aria-label="Applications" className="aa-rail-list">
              {needsYouGroups ? (
                needsYouGroups.map(group => (
                  <div key={group.key} className="aa-group">
                    <div className="aa-group-head">
                      <span>{group.label}</span>
                      <span className="aa-group-count">{group.items.length}</span>
                    </div>
                    {group.items.map(item => (
                      <QueueRow
                        key={item.id}
                        item={item}
                        selected={item.id === resolvedSelectedId}
                        onSelect={handleRowSelect}
                      />
                    ))}
                  </div>
                ))
              ) : (
                visibleItems.map(item => (
                  <QueueRow
                    key={item.id}
                    item={item}
                    selected={item.id === resolvedSelectedId}
                    onSelect={handleRowSelect}
                  />
                ))
              )}
            </div>

            {total > pageSize && (
              <div className="aa-rail-pager">
                <button
                  type="button"
                  className="aa-btn-secondary"
                  disabled={page === 0 || loading}
                  onClick={() => setPage(prev => Math.max(0, prev - 1))}
                >
                  Prev
                </button>
                <span>
                  {offset + 1}–{Math.min(offset + pageSize, total)} of {total}
                </span>
                <button
                  type="button"
                  className="aa-btn-secondary"
                  disabled={offset + pageSize >= total || loading}
                  onClick={() => setPage(prev => prev + 1)}
                >
                  Next
                </button>
              </div>
            )}
          </aside>

          <div className="aa-inspector-col">
            {selectedItem && (
              <Inspector
                item={selectedItem}
                lane={lane}
                position={selectedIndex >= 0 ? { current: selectedIndex + 1, total: visibleItems.length } : null}
                activeDocTab={docTab}
                onSelectDocTab={setDocTab}
                approveArmed={approveArmedId === selectedItem.id}
                busyAction={busyAction}
                hasPrev={selectedIndex > 0}
                hasNext={selectedIndex >= 0 && selectedIndex < visibleItems.length - 1}
                onPrev={() => {
                  if (selectedIndex > 0) onSelectId(visibleItems[selectedIndex - 1].id, { replace: true })
                }}
                onNext={() => {
                  if (selectedIndex >= 0 && selectedIndex < visibleItems.length - 1) {
                    onSelectId(visibleItems[selectedIndex + 1].id, { replace: true })
                  }
                }}
                onCloseMobile={onCloseInspector}
                onApprove={item => void handleApprove(item)}
                onSkip={item => scheduleUndoableResolve(item, 'skipped')}
                onMarkSent={item => scheduleUndoableResolve(item, 'sent')}
                onConfirmNotSent={item => void handleConfirmNotSent(item)}
                onRecheck={item => void handleRecheckSingle(item)}
                onRerender={item => void handleRerender(item)}
                onRegenerate={item => void handleRegenerateSingle(item)}
                regenerateDisabledReason={regenerateDisabledReason}
              />
            )}
          </div>
        </div>
      )}

      {pendingUndo && (
        <div className="aa-undo-toast" role="status" aria-live="polite">
          <span>
            {pendingUndo.resolution === 'sent' ? 'Marked as sent:' : 'Skipped:'}{' '}
            <strong>{pendingUndo.title}</strong>
          </span>
          <button type="button" className="aa-undo-btn" onClick={cancelPendingUndo}>
            Undo
          </button>
        </div>
      )}
    </section>
  )
}
