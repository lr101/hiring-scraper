import { useCallback, useEffect, useRef, useState } from 'react'
import AutoApplyInbox, { type InboxStatusData } from './AutoApplyInbox'
import Workspace from './autoApply/Workspace'
import {
  buildWorkspaceHash,
  parseWorkspaceHash,
  shouldPushInspectorHistory,
  type AutoApplyMode,
  type Channel,
  type WorkspaceLane,
  type WorkspaceTab,
} from './autoApply/workspaceModel'
import { NAVIGATION_EVENT } from './router'
import { SkeletonBlock, SkeletonLine } from './Skeleton'
import { sheetImportMessage } from './sheetImport'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type AutoApplySettingsData = {
  enabled: boolean
  mode: AutoApplyMode
  min_score: number
  manual_score: number
  daily_limit: number
  form_automation: boolean
  require_approval: boolean
  paused_at: string | null
  pause_reason: string | null
  digest_interval_hours: number
  channels: Channel[]
  sheet_url: string | null
  sheet_interval_minutes: number
  inbox_enabled: boolean
  updated_at: string | null
}

type CircuitBreakerStatus = {
  paused: boolean
  paused_at: string | null
  reason: string | null
  threshold: number
}

type SendWindowStatus = {
  start_hour: number
  end_hour: number
  timezone: string
  open: boolean
  next_open_at: string | null
}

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

type AutoApplyLiveStatus = {
  live_allowed: boolean
  send_window?: SendWindowStatus
  circuit_breaker?: CircuitBreakerStatus
  smtp: { configured: boolean }
  sent_copy?: {
    configured: boolean
    folder?: string | null
  }
  notify?: {
    configured: boolean
    recipient_configured?: boolean
    recipient_owned?: boolean
    last_sent_at?: string | null
  }
  inbox?: InboxStatusData
  sheet: {
    configured: boolean
    last_import_at: string | null
    last_attempt_at: string | null
    last_error: string | null
    row_count: number
  }
  counts: Record<string, number>
}

type AutoApplyStatusResponse = AutoApplyLiveStatus & {
  settings: AutoApplySettingsData
}

function formatDate(iso: string | null): string {
  if (!iso) return 'Never'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

function formatHour(hour: number): string {
  return `${String(hour).padStart(2, '0')}:00`
}

function extractLiveStatus(data: AutoApplyStatusResponse): AutoApplyLiveStatus {
  return {
    live_allowed: data.live_allowed ?? false,
    send_window: data.send_window,
    circuit_breaker: data.circuit_breaker,
    smtp: data.smtp,
    sent_copy: data.sent_copy,
    notify: data.notify,
    inbox: data.inbox,
    sheet: data.sheet,
    counts: data.counts,
  }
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
  const { smtp, sent_copy: sentCopy, notify, inbox, sheet, counts } = liveStatus
  const liveAllowed = liveStatus.live_allowed
  const sendWindow = liveStatus.send_window
  const breaker = liveStatus.circuit_breaker
  const notifyConfigured = Boolean(notify?.configured)
  const thresholdsDirty =
    Number(minScore) !== settings.min_score ||
    Number(manualScore) !== settings.manual_score ||
    Number(dailyLimit) !== settings.daily_limit
  const digestDirty = Number(digestInterval) !== (settings.digest_interval_hours ?? 12)
  const sheetDirty =
    sheetUrl.trim() !== (settings.sheet_url ?? '') ||
    Number(sheetInterval) !== settings.sheet_interval_minutes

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

  const statusTone = breaker?.paused
    ? 'failed'
    : !settings.enabled
      ? 'skipped'
      : settings.mode === 'live'
        ? 'sent'
        : 'dry_run_done'
  const statusLabel = breaker?.paused
    ? 'Paused (safety)'
    : !settings.enabled
      ? 'Off'
      : settings.mode === 'live'
        ? settings.require_approval
          ? 'Live · approval on'
          : 'Live · automatic'
        : 'Dry run'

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
                    : `Send hours: ${formatHour(sendWindow.start_hour)}–${formatHour(sendWindow.end_hour)} (${sendWindow.timezone}) · Resumes ${formatDate(sendWindow.next_open_at)}`
                }
              >
                {sendWindow.open
                  ? `${formatHour(sendWindow.start_hour)}–${formatHour(sendWindow.end_hour)}`
                  : `Resumes ${formatDate(sendWindow.next_open_at)}`}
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
      <div className="auto-apply-config">
        {saveMessage && <p className="settings-saved" role="status">{saveMessage}</p>}
        {saveError && <p className="settings-error" role="alert">{saveError}</p>}

        <section className="settings-section" aria-labelledby="auto-apply-safety-heading">
          <h2 id="auto-apply-safety-heading">Automation &amp; safety</h2>
          <div className="settings-row">
            <div className="settings-row-label">
              <h3 id="auto-apply-mode-heading">Mode &amp; channels</h3>
              <p>Dry run prepares documents and previews applications without contacting employers. Live mode submits by email or website between 07:00 and 22:00 within the shared daily cap.</p>
            </div>
            <div className="settings-row-control">
              <div className="settings-segmented" role="radiogroup" aria-labelledby="auto-apply-mode-heading">
                <button
                  type="button"
                  role="radio"
                  aria-checked={settings.mode === 'dry_run'}
                  disabled={saving}
                  onClick={() => void patchSettings({ mode: 'dry_run' })}
                >
                  Dry run
                </button>
                <button
                  type="button"
                  role="radio"
                  aria-checked={settings.mode === 'live'}
                  disabled={saving || !liveAllowed}
                  title={!liveAllowed ? 'Set RADIUS_AUTO_APPLY_LIVE=1 on the server to enable live mode' : undefined}
                  onClick={() => void patchSettings({ mode: 'live' })}
                >
                  Live
                </button>
              </div>
              {!liveAllowed && (
                <p className="settings-note">
                  Live sends are locked on the server. Set <code>RADIUS_AUTO_APPLY_LIVE=1</code> in the server environment to permit live mode.
                </p>
              )}
              <div className="auto-apply-channels">
                <label className="settings-check">
                  <input
                    type="checkbox"
                    checked={settings.channels.includes('email')}
                    disabled={saving}
                    onChange={event => toggleChannel('email', event.target.checked)}
                  />
                  Email channel
                </label>
                <label className="settings-check">
                  <input
                    type="checkbox"
                    checked={settings.channels.includes('form')}
                    disabled={saving}
                    onChange={event => toggleChannel('form', event.target.checked)}
                  />
                  Website applications
                </label>
              </div>
              {settings.channels.includes('form') && (
                <div>
                  <label className="settings-check">
                    <input
                      type="checkbox"
                      checked={settings.form_automation ?? false}
                      disabled={saving}
                      onChange={event => void patchSettings({ form_automation: event.target.checked })}
                    />
                    Allow automatic website submission, required account creation, and required terms / privacy consent
                  </label>
                  <p className="settings-note">
                    CAPTCHAs, verification codes and missing facts pause the job for you. Optional marketing stays off. With this off, website jobs stay <strong>Open to complete</strong>.
                  </p>
                </div>
              )}
            </div>
          </div>

          <div className="settings-row">
            <div className="settings-row-label">
              <h3>Approval before sending</h3>
              <p>Hold prepared live applications in Awaiting approval so you can review or edit them before clicking Approve &amp; send.</p>
            </div>
            <div className="settings-row-control">
              <label className="settings-check">
                <input
                  type="checkbox"
                  checked={settings.require_approval ?? false}
                  disabled={saving}
                  onChange={event => void patchSettings({ require_approval: event.target.checked })}
                />
                Review and approve each live application before sending
              </label>
              <p className="settings-note">
                Turning this off later never auto-sends rows already waiting in <strong>Awaiting approval</strong>.
              </p>
            </div>
          </div>
        </section>

        <section className="settings-section" aria-labelledby="auto-apply-targeting-heading">
          <h2 id="auto-apply-targeting-heading">Targeting &amp; pace</h2>
          <div className="settings-row">
            <div className="settings-row-label">
              <h3>Score band &amp; daily limit</h3>
              <p>Auto-apply targets eligible matches between the minimum score and manual threshold. Very fitting matches at or above the manual threshold stay for you.</p>
            </div>
            <div className="settings-row-control">
              <form
                className="auto-apply-thresholds"
                onSubmit={event => {
                  event.preventDefault()
                  void patchSettings({
                    min_score: Number(minScore),
                    manual_score: Number(manualScore),
                    daily_limit: Number(dailyLimit),
                  })
                }}
              >
                <label>
                  <span>Min score</span>
                  <input
                    type="number"
                    min={0}
                    max={100}
                    value={minScore}
                    disabled={saving}
                    onChange={event => setMinScore(event.target.value)}
                  />
                </label>
                <label>
                  <span>Manual threshold</span>
                  <input
                    type="number"
                    min={0}
                    max={100}
                    value={manualScore}
                    disabled={saving}
                    onChange={event => setManualScore(event.target.value)}
                  />
                </label>
                <label>
                  <span>Daily live limit</span>
                  <input
                    type="number"
                    min={1}
                    max={25}
                    value={dailyLimit}
                    disabled={saving}
                    onChange={event => setDailyLimit(event.target.value)}
                  />
                </label>
                <button type="submit" disabled={saving || !thresholdsDirty}>
                  {saving ? 'Saving…' : 'Save'}
                </button>
              </form>
            </div>
          </div>
        </section>

        <section className="settings-section" aria-labelledby="auto-apply-mailbox-heading">
          <h2 id="auto-apply-mailbox-heading">Mailbox, digests &amp; replies</h2>
          <div className="settings-row">
            <div className="settings-row-label">
              <h3>Application mailbox</h3>
              <p>Configured on the server via <code>RADIUS_APPLY_SMTP_*</code> and <code>RADIUS_APPLY_IMAP_*</code>. Credentials are never stored in the database; inbox polling is strictly read-only, and sent application emails are saved to your Sent folder via IMAP when configured.</p>
            </div>
            <div className="settings-row-control">
              <div className="auto-apply-mailbox">
                <span className={`auto-apply-chip auto-apply-chip-${smtp.configured ? 'sent' : 'skipped'}`}>
                  {smtp.configured ? 'SMTP configured' : 'SMTP not configured'}
                </span>
                {smtp.configured && sentCopy?.configured && (
                  <span className="auto-apply-chip auto-apply-chip-sent">
                    {sentCopy.folder ? `Sent copy enabled (${sentCopy.folder})` : 'Sent copy enabled (auto)'}
                  </span>
                )}
                <span className={`auto-apply-chip auto-apply-chip-${notifyConfigured ? 'sent' : 'skipped'}`}>
                  {notifyConfigured
                    ? `Digests every ${settings.digest_interval_hours ?? 12}h`
                    : 'Digests not configured'}
                </span>
                {notifyConfigured && notify?.last_sent_at && (
                  <span className="settings-note">Last digest: {formatDate(notify.last_sent_at)}</span>
                )}
              </div>
              <form
                className="settings-inline-form"
                onSubmit={event => {
                  event.preventDefault()
                  void patchSettings({ digest_interval_hours: Number(digestInterval) }, 'Digest schedule saved')
                }}
              >
                <label>
                  <span>Batch digest every (hours)</span>
                  <input
                    type="number"
                    className="auto-apply-interval"
                    min={1}
                    max={168}
                    value={digestInterval}
                    disabled={saving || sendingDigest}
                    onChange={event => setDigestInterval(event.target.value)}
                  />
                </label>
                <button type="submit" disabled={saving || sendingDigest || !digestDirty}>Save</button>
                <button
                  type="button"
                  className="auto-apply-secondary-btn"
                  disabled={sendingDigest || saving || !notifyConfigured || !settings.enabled}
                  onClick={() => void handleSendDigestNow()}
                >
                  {sendingDigest ? 'Sending…' : 'Send digest now'}
                </button>
              </form>
              {digestMessage && <span className="settings-saved" role="status">{digestMessage}</span>}
              {digestError && <p className="settings-error" role="alert">{digestError}</p>}

              <div className="auto-apply-mailbox">
                <span className={`auto-apply-chip auto-apply-chip-${inbox?.configured ? 'sent' : 'skipped'}`}>
                  {inbox?.configured ? `Inbox connected (${inbox.folder})` : 'Inbox not configured'}
                </span>
                {inbox?.configured && settings.inbox_enabled && (
                  <span className="settings-note">Last poll: {formatDate(inbox.last_poll_at)}</span>
                )}
              </div>
              <label className="settings-check">
                <input
                  type="checkbox"
                  checked={settings.inbox_enabled}
                  disabled={saving}
                  onChange={event => void patchSettings({ inbox_enabled: event.target.checked })}
                />
                Read employer replies
              </label>
              <p className="settings-note">
                {settings.inbox_enabled
                  ? 'Radius polls new mail every 5 minutes and classifies replies in Replies.'
                  : 'Off: Radius never connects to IMAP or sends mail text to the model.'}
              </p>
              {inbox?.last_error && (
                <p className="settings-error" role="alert">Inbox error: {inbox.last_error}</p>
              )}
              {!smtp.configured && (
                <p className="settings-note">
                  Set <code>RADIUS_APPLY_SMTP_HOST</code>, <code>RADIUS_APPLY_SMTP_USER</code>, <code>RADIUS_APPLY_SMTP_PASSWORD</code> (or <code>_FILE</code>) and <code>RADIUS_APPLY_FROM</code> to send email applications.
                </p>
              )}
              {notify?.recipient_configured && notify.recipient_owned === false && (
                <p className="settings-error" role="alert">
                  Reminders are off: <code>RADIUS_AUTO_APPLY_NOTIFY_TO</code> must be your own address.
                </p>
              )}
            </div>
          </div>
        </section>

        <section className="settings-section" aria-labelledby="auto-apply-sheet-heading">
          <h2 id="auto-apply-sheet-heading">Manual applications sheet</h2>
          <div className="settings-row">
            <div className="settings-row-label">
              <h3>Google Sheets tracking</h3>
              <p>Read-only link (“anyone with the link can view”). Imported rows prevent duplicate applications and count toward Journey momentum. Notes/Salary columns are discarded.</p>
            </div>
            <div className="settings-row-control">
              <form
                className="settings-inline-form auto-apply-sheet-form"
                onSubmit={event => {
                  event.preventDefault()
                  void patchSettings({
                    sheet_url: sheetUrl.trim() || null,
                    sheet_interval_minutes: Number(sheetInterval),
                  }, 'Sheet settings saved')
                }}
              >
                <input
                  type="url"
                  aria-label="Google Sheets URL"
                  placeholder="https://docs.google.com/spreadsheets/d/…/edit#gid=0"
                  value={sheetUrl}
                  disabled={saving || importing}
                  onChange={event => { setSheetUrl(event.target.value); setImportError(''); setImportMessage('') }}
                />
                <input
                  type="number"
                  aria-label="Import interval in minutes"
                  className="auto-apply-interval"
                  min={5}
                  max={1440}
                  value={sheetInterval}
                  disabled={saving || importing}
                  onChange={event => setSheetInterval(event.target.value)}
                  title="Import interval (minutes)"
                />
                <button type="submit" disabled={saving || importing || !sheetDirty}>Save</button>
                <button
                  type="button"
                  className="auto-apply-secondary-btn"
                  disabled={importing || saving || !sheetUrl.trim()}
                  onClick={() => void handleImportNow()}
                >
                  {importing ? 'Importing…' : 'Import now'}
                </button>
              </form>
              <p className="settings-note">
                {sheet.configured
                  ? `${sheet.row_count} imported row${sheet.row_count === 1 ? '' : 's'} · Last import: ${formatDate(sheet.last_import_at)}`
                  : 'No sheet linked yet.'}
              </p>
              {importMessage && <span className="settings-saved" role="status">{importMessage}</span>}
              {(importError || sheet.last_error) && (
                <p className="settings-error" role="alert">{importError || sheet.last_error}</p>
              )}
            </div>
          </div>
        </section>

        <p className="settings-note auto-apply-config-footer">
          Looking for AI provider connection, application model or matching settings? Manage them in{' '}
          <a className="auto-apply-inbox-link" href="/settings#applications">Settings</a>.
        </p>
      </div>
    )}
  </>
}
