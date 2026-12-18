import { useCallback, useEffect, useRef, useState } from 'react'
import AutoApplyInbox from './AutoApplyInbox'
import {
  AutoApplyConfigPanel,
  autoApplyStatusMeta,
  extractLiveStatus,
  formatAutoApplyDate,
  type AutoApplyLiveStatus,
  type AutoApplySettingsData,
  type AutoApplyStatusResponse,
} from './autoApply/AutoApplyConfigPanel'
import Workspace from './autoApply/Workspace'
import {
  buildWorkspaceHash,
  parseWorkspaceHash,
  shouldPushInspectorHistory,
  type Channel,
  type WorkspaceLane,
  type WorkspaceTab,
} from './autoApply/workspaceModel'
import { NAVIGATION_EVENT } from './router'
import { SkeletonBlock, SkeletonLine } from './Skeleton'
import { sheetImportMessage } from './sheetImport'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type ScorecardData = {
  window_days: number
  totals: Record<string, number>
  inbox_replies: {
    confirmed: Record<string, number>
    suggested: Record<string, number>
  }
  journey_comparison: {
    auto_applied: Record<string, number>
    manual: Record<string, number>
  }
}

function formatHour(hour: number): string {
  return `${String(hour).padStart(2, '0')}:00`
}

export default function AutoApplySettings() {
  const initialRoute = parseWorkspaceHash(window.location.hash)
  const [activeTab, setActiveTab] = useState<WorkspaceTab>(initialRoute.tab)
  const [activeLane, setActiveLane] = useState<WorkspaceLane>(initialRoute.lane)
  const [selectedId, setSelectedId] = useState<number | null>(initialRoute.selectedId)

  const [savedSettings, setSavedSettings] = useState<AutoApplySettingsData | null>(null)
  const [liveStatus, setLiveStatus] = useState<AutoApplyLiveStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [saving, setSaving] = useState(false)
  const [saveMessage, setSaveMessage] = useState('')
  const [saveError, setSaveError] = useState('')

  const [minScore, setMinScore] = useState('60')
  const [manualScore, setManualScore] = useState('85')
  const [dailyLimit, setDailyLimit] = useState('25')
  const [digestInterval, setDigestInterval] = useState('12')
  const [sendingDigest, setSendingDigest] = useState(false)
  const [digestMessage, setDigestMessage] = useState('')
  const [digestError, setDigestError] = useState('')
  const [resuming, setResuming] = useState(false)
  const [rerunningDryRun, setRerunningDryRun] = useState(false)
  const [rerunMessage, setRerunMessage] = useState('')
  const [actionError, setActionError] = useState('')
  const [scorecard, setScorecard] = useState<ScorecardData | null>(null)
  const [sheetUrl, setSheetUrl] = useState('')
  const [sheetInterval, setSheetInterval] = useState('30')
  const [importing, setImporting] = useState(false)
  const [importMessage, setImportMessage] = useState('')
  const [importError, setImportError] = useState('')
  const statusAbortRef = useRef<AbortController | null>(null)

  const isInspectorHistoryEntry = useCallback((): boolean => {
    const state = window.history.state as { aaInspectorEntry?: unknown } | null
    return Boolean(state && typeof state === 'object' && state.aaInspectorEntry === true)
  }, [])

  const updateHash = useCallback((
    tab: WorkspaceTab,
    lane: WorkspaceLane,
    id: number | null,
    options: { push?: boolean; preserveInspectorState?: boolean } = {},
  ) => {
    const nextHash = buildWorkspaceHash(tab, lane, id)
    const nextUrl = `${window.location.pathname}${window.location.search}${nextHash}`
    const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`
    if (options.push) {
      if (currentUrl !== nextUrl) {
        window.history.pushState({ aaInspectorEntry: true }, '', nextUrl)
      }
      return
    }
    const existingState =
      window.history.state && typeof window.history.state === 'object'
        ? (window.history.state as Record<string, unknown>)
        : null
    const nextState = options.preserveInspectorState && isInspectorHistoryEntry()
      ? existingState
      : existingState
        ? { ...existingState, aaInspectorEntry: false }
        : null
    if (currentUrl !== nextUrl || (existingState?.aaInspectorEntry === true && !options.preserveInspectorState)) {
      window.history.replaceState(nextState, '', nextUrl)
    }
  }, [isInspectorHistoryEntry])

  const handleCloseInspector = useCallback(() => {
    if (isInspectorHistoryEntry() && window.history.length > 1) {
      window.history.back()
      return
    }
    setSelectedId(null)
    updateHash('queue', activeLane, null, { push: false, preserveInspectorState: false })
  }, [activeLane, isInspectorHistoryEntry, updateHash])

  const selectTab = useCallback((tab: WorkspaceTab) => {
    if (tab === 'queue' && activeTab === 'queue' && selectedId !== null) {
      handleCloseInspector()
      return
    }
    const nextSelected = tab === 'queue' ? selectedId : null
    setActiveTab(tab)
    setSelectedId(nextSelected)
    updateHash(tab, activeLane, nextSelected, { push: false, preserveInspectorState: false })
  }, [activeTab, activeLane, selectedId, handleCloseInspector, updateHash])

  const handleLaneChange = useCallback((lane: WorkspaceLane, nextSelected: number | null = null) => {
    setActiveTab('queue')
    setActiveLane(lane)
    setSelectedId(nextSelected)
    updateHash('queue', lane, nextSelected, { push: false, preserveInspectorState: false })
  }, [updateHash])

  const handleSelectId = useCallback((nextId: number | null, options: { replace?: boolean } = {}) => {
    const push = shouldPushInspectorHistory(selectedId, nextId, options.replace)
    setSelectedId(nextId)
    updateHash('queue', activeLane, nextId, {
      push,
      preserveInspectorState: nextId !== null,
    })
  }, [activeLane, selectedId, updateHash])

  useEffect(() => {
    const syncFromLocation = () => {
      const parsed = parseWorkspaceHash(window.location.hash)
      setActiveTab(parsed.tab)
      setActiveLane(parsed.lane)
      setSelectedId(parsed.selectedId)
    }
    window.addEventListener('hashchange', syncFromLocation)
    window.addEventListener('popstate', syncFromLocation)
    window.addEventListener(NAVIGATION_EVENT, syncFromLocation)
    return () => {
      window.removeEventListener('hashchange', syncFromLocation)
      window.removeEventListener('popstate', syncFromLocation)
      window.removeEventListener(NAVIGATION_EVENT, syncFromLocation)
    }
  }, [])

  const syncAllFormFields = useCallback((settings: AutoApplySettingsData) => {
    setMinScore(String(settings.min_score))
    setManualScore(String(settings.manual_score))
    setDailyLimit(String(settings.daily_limit))
    setDigestInterval(String(settings.digest_interval_hours ?? 12))
    setSheetUrl(settings.sheet_url ?? '')
    setSheetInterval(String(settings.sheet_interval_minutes))
  }, [])

  const loadInitial = useCallback(async (signal?: AbortSignal) => {
    try {
      const response = await fetch(`${API}/api/v1/auto-apply`, { cache: 'no-store', signal })
      if (!response.ok) throw new Error('Could not load auto-apply settings.')
      const data: AutoApplyStatusResponse = await response.json()
      setSavedSettings(data.settings)
      setLiveStatus(extractLiveStatus(data))
      syncAllFormFields(data.settings)
      setLoadError('')
    } catch (error) {
      if (!signal?.aborted) {
        setLoadError(error instanceof Error ? error.message : 'Could not load auto-apply settings.')
      }
    } finally {
      if (!signal?.aborted) setLoading(false)
    }
  }, [syncAllFormFields])

  const refreshLiveStatus = useCallback(async () => {
    statusAbortRef.current?.abort()
    const controller = new AbortController()
    statusAbortRef.current = controller
    try {
      const response = await fetch(`${API}/api/v1/auto-apply`, {
        cache: 'no-store',
        signal: controller.signal,
      })
      if (!response.ok) return
      const data: AutoApplyStatusResponse = await response.json()
      if (!controller.signal.aborted) {
        setLiveStatus(extractLiveStatus(data))
      }
    } catch {
    }
  }, [])

  const refreshScorecard = useCallback(async () => {
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/scorecard?days=30`, { cache: 'no-store' })
      if (response.ok) {
        setScorecard((await response.json()) as ScorecardData)
      }
    } catch {
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    void loadInitial(controller.signal)
    void refreshScorecard()
    return () => {
      controller.abort()
      statusAbortRef.current?.abort()
    }
  }, [loadInitial, refreshScorecard])

  const handleDataMutated = useCallback(async () => {
    await refreshLiveStatus()
    await refreshScorecard()
  }, [refreshLiveStatus, refreshScorecard])

  async function patchSettings(patch: Record<string, unknown>, feedback = 'Saved') {
    setSaving(true)
    setSaveError('')
    setSaveMessage('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(patch),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not save auto-apply settings.')
      }
      const parsed = data as AutoApplyStatusResponse
      setSavedSettings(parsed.settings)
      setLiveStatus(extractLiveStatus(parsed))
      if ('min_score' in patch) setMinScore(String(parsed.settings.min_score))
      if ('manual_score' in patch) setManualScore(String(parsed.settings.manual_score))
      if ('daily_limit' in patch) setDailyLimit(String(parsed.settings.daily_limit))
      if ('digest_interval_hours' in patch) setDigestInterval(String(parsed.settings.digest_interval_hours ?? 12))
      if ('sheet_url' in patch) setSheetUrl(parsed.settings.sheet_url ?? '')
      if ('sheet_interval_minutes' in patch) setSheetInterval(String(parsed.settings.sheet_interval_minutes))
      setSaveMessage(feedback)
    } catch (error) {
      setSaveError(error instanceof Error ? error.message : 'Could not save auto-apply settings.')
    } finally {
      setSaving(false)
    }
  }

  async function handleImportNow() {
    setImporting(true)
    setImportError('')
    setImportMessage('')
    try {
      const trimmed = sheetUrl.trim()
      if (savedSettings && trimmed !== (savedSettings.sheet_url ?? '')) {
        await patchSettings({ sheet_url: trimmed || null }, 'Sheet link saved')
      }
      const response = await fetch(`${API}/api/v1/auto-apply/sheet/import`, { method: 'POST' })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : 'Sheet import failed.')
      }
      setImportMessage(sheetImportMessage(data))
      await refreshLiveStatus()
    } catch (error) {
      setImportError(error instanceof Error ? error.message : 'Sheet import failed.')
      await refreshLiveStatus()
    } finally {
      setImporting(false)
    }
  }

  async function handleSendDigestNow() {
    setSendingDigest(true)
    setDigestError('')
    setDigestMessage('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/digest/send`, { method: 'POST' })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not send update digest.')
      }
      const sent = Number(data?.sent ?? 0)
      setDigestMessage(sent > 0 ? 'Update digest sent.' : 'Nothing new to include in a digest right now.')
      await refreshLiveStatus()
    } catch (error) {
      setDigestError(error instanceof Error ? error.message : 'Could not send update digest.')
    } finally {
      setSendingDigest(false)
    }
  }

  async function handleResume() {
    setResuming(true)
    setActionError('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/resume`, { method: 'POST' })
      if (response.ok) {
        const data = (await response.json()) as AutoApplyStatusResponse
        setSavedSettings(data.settings)
        setLiveStatus(extractLiveStatus(data))
      } else {
        const err = (await response.json().catch(() => ({}))) as { detail?: string }
        setActionError(err.detail || 'Could not resume auto-apply.')
      }
    } finally {
      setResuming(false)
    }
  }

  async function handleRerunDryRun() {
    setRerunningDryRun(true)
    setActionError('')
    setRerunMessage('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/rerun-dry-run`, { method: 'POST' })
      if (response.ok) {
        const data = (await response.json()) as {
          queued: number
          skipped: number
          total: number
          reasons?: Record<string, number>
          status?: AutoApplyStatusResponse
        }
        if (data.status) {
          setSavedSettings(data.status.settings)
          setLiveStatus(extractLiveStatus(data.status))
        } else {
          await refreshLiveStatus()
        }
        await refreshScorecard()
        const detail = Object.entries(data.reasons ?? {})
          .map(([reason, count]) => `${count} ${reason}`)
          .join(', ')
        setRerunMessage(
          data.queued > 0
            ? `Queued ${data.queued} dry-run ${data.queued === 1 ? 'application' : 'applications'} in live mode${data.skipped ? ` (${data.skipped} skipped${detail ? `: ${detail}` : ''})` : ''}.`
            : `No eligible dry-run applications to queue${data.skipped ? ` (${data.skipped} skipped${detail ? `: ${detail}` : ''})` : ''}.`,
        )
      } else {
        const err = (await response.json().catch(() => ({}))) as { detail?: string }
        setActionError(err.detail || 'Could not rerun dry-run applications in live mode.')
      }
    } finally {
      setRerunningDryRun(false)
    }
  }

  function toggleChannel(channel: Channel, checked: boolean) {
    if (!savedSettings) return
    const next = checked
      ? Array.from(new Set([...savedSettings.channels, channel]))
      : savedSettings.channels.filter(item => item !== channel)
    void patchSettings({ channels: next })
  }

  if (loading) {
    return (
      <>
        <header className="aa-topbar">
          <h1>Auto-apply</h1>
        </header>
        <div className="auto-apply-loading" aria-busy="true">
          <SkeletonBlock width={280} height={36} radius={8} />
          <SkeletonLine width={340} height={14} />
        </div>
      </>
    )
  }

  if (!savedSettings || !liveStatus) {
    return (
      <>
        <header className="aa-topbar">
          <h1>Auto-apply</h1>
        </header>
        <p className="settings-error" role="alert">
          {loadError || 'Auto-apply is unavailable.'}{' '}
          <button type="button" className="text-button" onClick={() => void loadInitial()}>Retry</button>
        </p>
      </>
    )
  }

  const settings = savedSettings
  const { inbox, counts } = liveStatus
  const liveAllowed = liveStatus.live_allowed
  const sendWindow = liveStatus.send_window
  const breaker = liveStatus.circuit_breaker

  const awaitingCount = counts.awaiting_approval ?? 0
  const uncertainCount = counts.uncertain ?? 0
  const activeManualCount =
    settings.mode === 'live' ? (counts.manual_live ?? 0) : (counts.manual_dry_run ?? 0)
  const needsYouCount = awaitingCount + uncertainCount + activeManualCount
  const inboxSuggestions = inbox?.counts.suggestions ?? 0
  const sentToday = counts.sent_today ?? 0
  const dailyCap = Math.max(1, counts.daily_limit ?? settings.daily_limit)
  const capPct = Math.min(100, Math.round((sentToday / dailyCap) * 100))

  const totalLedger =
    (counts.queued ?? 0) +
    (counts.preparing ?? 0) +
    awaitingCount +
    (counts.ready ?? 0) +
    (counts.sending ?? 0) +
    (counts.sent ?? 0) +
    (counts.dry_run_done ?? 0) +
    (counts.needs_manual ?? 0) +
    (counts.failed ?? 0) +
    (counts.skipped ?? 0) +
    uncertainCount

  const { tone: statusTone, label: statusLabel } = autoApplyStatusMeta(settings, breaker)

  return <>
    <header className="aa-topbar" aria-label="Auto-apply workspace header">
      <div className="aa-topbar-left">
        <h1>Auto-apply</h1>
        <span className={`auto-apply-chip auto-apply-chip-${statusTone}`}>{statusLabel}</span>
        <div className="aa-topbar-metrics" aria-label="Daily cap and 30-day summary">
          <span className="aa-cap-meter" title={`Scores ${settings.min_score}–${Math.max(settings.min_score, settings.manual_score - 1)}`}>
            <span className="aa-cap-label">Today <strong>{sentToday}/{dailyCap}</strong></span>
            <span className="aa-cap-track" aria-hidden="true">
              <span className="aa-cap-fill" style={{ width: `${capPct}%` }} />
            </span>
          </span>
          {sendWindow && (
            <>
              <span className="aa-dot" aria-hidden="true">·</span>
              <span
                className="aa-send-window"
                title={
                  sendWindow.open
                    ? `Send hours: ${formatHour(sendWindow.start_hour)}–${formatHour(sendWindow.end_hour)} (${sendWindow.timezone})`
                    : `Send hours: ${formatHour(sendWindow.start_hour)}–${formatHour(sendWindow.end_hour)} (${sendWindow.timezone}) · Resumes ${formatAutoApplyDate(sendWindow.next_open_at)}`
                }
              >
                {sendWindow.open
                  ? `${formatHour(sendWindow.start_hour)}–${formatHour(sendWindow.end_hour)}`
                  : `Resumes ${formatAutoApplyDate(sendWindow.next_open_at)}`}
              </span>
            </>
          )}
          <span className="aa-dot" aria-hidden="true">·</span>
          <span className="aa-outcomes-inline">
            30d: <strong>{scorecard?.totals.sent ?? counts.sent ?? 0}</strong> sent
            {' · '}<strong>{scorecard?.totals.bounced ?? 0}</strong> bounced
            {uncertainCount > 0 && (
              <>
                {' · '}
                <button
                  type="button"
                  className="text-button aa-metric-link"
                  onClick={() => handleLaneChange('needs_you', null)}
                >
                  {uncertainCount} unclear
                </button>
              </>
            )}
          </span>
        </div>
      </div>

      <div className="aa-topbar-right">
        <div className="aa-section-switch" role="tablist" aria-label="Auto-apply sections">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'queue'}
            className={activeTab === 'queue' ? 'active' : ''}
            onClick={() => selectTab('queue')}
          >
            Queue
            {needsYouCount > 0 && <span className="auto-apply-tab-badge">{needsYouCount}</span>}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'inbox'}
            className={activeTab === 'inbox' ? 'active' : ''}
            onClick={() => selectTab('inbox')}
          >
            Replies
            {inboxSuggestions > 0 && <span className="auto-apply-tab-badge">{inboxSuggestions}</span>}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'settings'}
            className={activeTab === 'settings' ? 'active' : ''}
            onClick={() => selectTab('settings')}
          >
            Configuration
          </button>
        </div>

        <button
          type="button"
          className={settings.enabled ? 'auto-apply-secondary-btn' : 'auto-apply-primary-btn'}
          disabled={saving}
          onClick={() => void patchSettings({ enabled: !settings.enabled }, settings.enabled ? 'Auto-apply paused' : 'Auto-apply enabled')}
        >
          {settings.enabled ? 'Pause' : 'Enable'}
        </button>
      </div>
    </header>

    {breaker?.paused && (
      <div className="auto-apply-alert-banner" role="alert">
        <div>
          <strong>Sending paused by safety circuit breaker</strong>
          <p>{breaker.reason || 'Consecutive send issues were detected. Inbox polling and sheet sync continue normally.'}</p>
        </div>
        <button
          type="button"
          className="auto-apply-primary-btn"
          disabled={resuming}
          onClick={() => void handleResume()}
        >
          {resuming ? 'Resuming…' : 'Resume sending'}
        </button>
      </div>
    )}

    {actionError && <p className="settings-error" role="alert">{actionError}</p>}

    {activeTab === 'queue' && (
      <Workspace
        lane={activeLane}
        selectedId={selectedId}
        settingsMode={settings.mode}
        settingsEnabled={settings.enabled}
        liveAllowed={liveAllowed}
        breakerPaused={Boolean(breaker?.paused)}
        requireApproval={settings.require_approval}
        dryRunDoneCount={counts.dry_run_done ?? 0}
        totalLedger={totalLedger}
        onLaneChange={handleLaneChange}
        onSelectId={handleSelectId}
        onCloseInspector={handleCloseInspector}
        onOpenSettings={() => selectTab('settings')}
        onDataMutated={handleDataMutated}
        onRerunDryRun={handleRerunDryRun}
        rerunningDryRun={rerunningDryRun}
        rerunMessage={rerunMessage}
      />
    )}

    {activeTab === 'inbox' && (
      <section className="auto-apply-tab-panel" aria-label="Employer replies inbox">
        <AutoApplyInbox
          inboxStatus={inbox}
          onChanged={handleDataMutated}
          standalone
          onOpenSettings={() => selectTab('settings')}
        />
      </section>
    )}

    {activeTab === 'settings' && (
      <AutoApplyConfigPanel
        settings={settings}
        liveStatus={liveStatus}
        saving={saving}
        saveMessage={saveMessage}
        saveError={saveError}
        minScore={minScore}
        manualScore={manualScore}
        dailyLimit={dailyLimit}
        digestInterval={digestInterval}
        sendingDigest={sendingDigest}
        digestMessage={digestMessage}
        digestError={digestError}
        sheetUrl={sheetUrl}
        sheetInterval={sheetInterval}
        importing={importing}
        importMessage={importMessage}
        importError={importError}
        onMinScoreChange={setMinScore}
        onManualScoreChange={setManualScore}
        onDailyLimitChange={setDailyLimit}
        onDigestIntervalChange={setDigestInterval}
        onSheetUrlChange={value => { setSheetUrl(value); setImportError(''); setImportMessage('') }}
        onSheetIntervalChange={setSheetInterval}
        onPatchSettings={patchSettings}
        onToggleChannel={toggleChannel}
        onSendDigestNow={handleSendDigestNow}
        onImportNow={handleImportNow}
      />
    )}
  </>
}
