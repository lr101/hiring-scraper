import { useCallback, useEffect, useRef, useState } from 'react'
import ManualQueue, { type ManualSummary } from './ManualQueue'
import AutoApplicationPreview from './AutoApplicationPreview'
import AutoApplyInbox, { type InboxStatusData } from './AutoApplyInbox'
import { SkeletonBlock, SkeletonLine } from './Skeleton'
import { sheetImportMessage } from './sheetImport'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type AutoApplyMode = 'dry_run' | 'live'
type Channel = 'email' | 'form'
type WorkspaceTab = 'queue' | 'inbox' | 'settings'
type LedgerState =
  | 'queued'
  | 'preparing'
  | 'awaiting_approval'
  | 'ready'
  | 'sending'
  | 'sent'
  | 'dry_run_done'
  | 'needs_manual'
  | 'failed'
  | 'skipped'
  | 'uncertain'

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

type NotificationStatus = 'sent' | 'skipped' | 'pending' | 'not_configured' | 'failed'

type AutoApplicationItem = {
  id: number
  job_id: number | null
  job_title: string | null
  company_name: string | null
  channel: Channel
  target: string
  mode: AutoApplyMode
  state: LedgerState
  send_attempted: boolean
  reason: string | null
  attempts: number
  next_attempt_at: string | null
  created_at: string
  updated_at: string
  sent_at: string | null
  notified_at: string | null
  notification_status: NotificationStatus | null
  message_id?: string | null
  has_documents?: boolean
  log?: Array<{ at: string; kind: string; text: string }>
}

const STATE_LABELS: Record<LedgerState, string> = {
  queued: 'Queued',
  preparing: 'Preparing',
  awaiting_approval: 'Awaiting approval',
  ready: 'Ready',
  sending: 'Sending',
  sent: 'Sent',
  dry_run_done: 'Dry run',
  needs_manual: 'Needs manual',
  failed: 'Failed',
  skipped: 'Left for you',
  uncertain: 'Check status',
}

function readTabFromHash(): WorkspaceTab {
  const hash = window.location.hash.replace(/^#/, '').toLowerCase()
  if (hash === 'inbox') return 'inbox'
  if (hash === 'settings' || hash === 'config') return 'settings'
  return 'queue'
}

function isFormReady(item: AutoApplicationItem): boolean {
  return item.state === 'needs_manual' && item.reason === 'form_ready'
}

function formatStateLabel(item: AutoApplicationItem): string {
  if (isFormReady(item)) return 'Open to complete'
  return STATE_LABELS[item.state] ?? item.state
}

function formatNotificationStatus(item: AutoApplicationItem, notifyConfigured: boolean): string | null {
  if (!isFormReady(item)) return null
  const status: NotificationStatus =
    item.notification_status ??
    (item.notified_at ? 'sent' : notifyConfigured ? 'pending' : 'not_configured')
  if (status === 'sent') {
    return item.notified_at ? `Notification: sent (${formatDate(item.notified_at)})` : 'Notification: sent'
  }
  if (status === 'skipped') return 'Notification: skipped'
  if (status === 'pending') return 'Notification: pending'
  if (status === 'failed') return 'Notification: failed'
  return 'Notification: not configured'
}

function isHttpUrl(value: string | null | undefined): boolean {
  return typeof value === 'string' && /^https?:\/\//i.test(value.trim())
}

function formatReason(item: AutoApplicationItem): string | null {
  if (!item.reason) return null
  if (item.reason === 'very_fitting_manual') {
    return 'Very fitting match — left for you to apply personally.'
  }
  if (item.reason === 'ambiguous_channel') return 'No clear application email or website was found.'
  if (item.reason === 'bounced') return 'The email bounced. Check the recipient before applying again.'
  if (item.reason === 'form_ready') {
    return 'Web-form application — open the apply link to complete manually.'
  }
  if (item.reason === 'sheet_stale') {
    return 'Waiting for a fresh import of your manual-applications sheet.'
  }
  if (item.reason === 'chatgpt_not_connected') {
    return 'Waiting for your AI provider to be connected in Settings.'
  }
  if (item.reason === 'form_automation_off') {
    return 'Website automation is turned off.'
  }
  if (item.reason === 'circuit_breaker_paused') {
    return 'Sending paused by the safety circuit breaker.'
  }
  if (item.reason === 'outside_send_window') {
    return 'Waiting for the sending window (07:00–22:00).'
  }
  if (item.reason === 'company_cooldown') {
    return 'Recently applied to this company — another role is allowed 15 days later.'
  }
  if (item.reason === 'company_active_radius') {
    return 'Active application at this company in Journey.'
  }
  if (item.reason === 'company_active_sheet') {
    return 'Active application at this company in your sheet.'
  }
  if (item.reason === 'company_active_ledger') {
    return 'Another application to this company is already in progress.'
  }
  return item.reason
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
  const [activeTab, setActiveTab] = useState<WorkspaceTab>(readTabFromHash)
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
  const [approvingId, setApprovingId] = useState<number | null>(null)
  const [actionError, setActionError] = useState('')
  const [scorecard, setScorecard] = useState<ScorecardData | null>(null)
  const [sheetUrl, setSheetUrl] = useState('')
  const [sheetInterval, setSheetInterval] = useState('30')
  const [importing, setImporting] = useState(false)
  const [importMessage, setImportMessage] = useState('')
  const [importError, setImportError] = useState('')

  const [items, setItems] = useState<AutoApplicationItem[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(0)
  const [stateFilter, setStateFilter] = useState<string>('all')
  const [manual, setManual] = useState<ManualSummary | null>(null)
  const [listError, setListError] = useState('')
  const [modeFilter, setModeFilter] = useState<AutoApplyMode | null>(null)
  const [blocker, setBlocker] = useState('')
  const manualMode = stateFilter === 'needs_manual' ? modeFilter ?? savedSettings?.mode ?? 'dry_run' : null
  const [listReloadKey, setListReloadKey] = useState(0)
  const [loadingList, setLoadingList] = useState(false)
  const [resolvingId, setResolvingId] = useState<number | null>(null)
  const [confirmNotSentId, setConfirmNotSentId] = useState<number | null>(null)
  const [expandedIds, setExpandedIds] = useState<Set<number>>(() => new Set())
  const statusAbortRef = useRef<AbortController | null>(null)
  const pageSize = 20
  const offset = page * pageSize

  const selectTab = useCallback((tab: WorkspaceTab) => {
    setActiveTab(tab)
    const nextHash = `#${tab}`
    if (window.location.hash !== nextHash) {
      window.history.replaceState(null, '', `${window.location.pathname}${window.location.search}${nextHash}`)
    }
  }, [])

  useEffect(() => {
    const onHashChange = () => setActiveTab(readTabFromHash())
    window.addEventListener('hashchange', onHashChange)
    return () => window.removeEventListener('hashchange', onHashChange)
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

  useEffect(() => {
    const controller = new AbortController()
    setLoadingList(true)
    const params = new URLSearchParams({ offset: String(page * pageSize), limit: String(pageSize) })
    if (stateFilter !== 'all') params.set('state', stateFilter)
    if (manualMode) {
      params.set('mode', manualMode)
      if (blocker) params.set('blocker', blocker)
    }
    fetch(`${API}/api/v1/auto-apply/applications?${params.toString()}`, {
      cache: 'no-store',
      signal: controller.signal,
    })
      .then(response => {
        if (!response.ok) throw new Error()
        return response.json() as Promise<{ items: AutoApplicationItem[]; total: number } & ManualSummary>
      })
      .then(data => {
        if (controller.signal.aborted) return
        setListError('')
        setManual(stateFilter === 'needs_manual' ? data : null)
        if (page > 0 && data.total <= page * pageSize) setPage(0)
        if (stateFilter === 'needs_manual' && blocker && !data.blockers[blocker]) setBlocker('')
        setItems(data.items ?? [])
        setTotal(data.total ?? 0)
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setListError('Could not refresh applications. Try again.')
          setItems([])
          setTotal(0)
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingList(false)
      })
    return () => controller.abort()
  }, [stateFilter, page, listReloadKey, manualMode, blocker])

  const reloadActivity = useCallback(() => {
    setListReloadKey(prev => prev + 1)
  }, [])

  useEffect(() => {
    if (activeTab !== 'queue' || stateFilter !== 'needs_manual' || !manual?.recheck?.running) return
    const timer = window.setInterval(() => {
      reloadActivity()
      void refreshLiveStatus()
    }, 10000)
    return () => window.clearInterval(timer)
  }, [activeTab, stateFilter, manual?.recheck?.running, reloadActivity, refreshLiveStatus])

  async function recheckManual() {
    const response = await fetch(`${API}/api/v1/auto-apply/recheck-manual`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode: manualMode }),
    })
    const data = await response.json().catch(() => null)
    if (!response.ok) throw new Error(data?.detail || 'Could not start re-evaluation.')
    setManual(prev => prev && { ...prev, recheck: data })
    setPage(0)
    setBlocker('')
    reloadActivity()
  }

  const handleInboxChanged = useCallback(async () => {
    reloadActivity()
    await refreshLiveStatus()
    await refreshScorecard()
  }, [reloadActivity, refreshLiveStatus, refreshScorecard])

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

  async function handleResolve(id: number, resolution: 'sent' | 'skipped', confirmNotSent = false) {
    setResolvingId(id)
    setActionError('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/applications/${id}/resolve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resolution, confirm_not_sent: confirmNotSent }),
      })
      if (response.ok) {
        setConfirmNotSentId(prev => (prev === id ? null : prev))
        reloadActivity()
        await refreshLiveStatus()
        await refreshScorecard()
      } else {
        const err = (await response.json().catch(() => ({}))) as { detail?: string }
        setActionError(err.detail || 'Could not update this application.')
      }
    } finally {
      setResolvingId(null)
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
        reloadActivity()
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

  async function handleApprove(id: number) {
    setApprovingId(id)
    setActionError('')
    try {
      const response = await fetch(`${API}/api/v1/auto-apply/applications/${id}/approve`, { method: 'POST' })
      if (response.ok) {
        reloadActivity()
        await refreshLiveStatus()
        await refreshScorecard()
      } else {
        const err = (await response.json().catch(() => ({}))) as { detail?: string }
        setActionError(err.detail || 'Could not approve this application.')
      }
    } finally {
      setApprovingId(null)
    }
  }

  function jumpToQueueFilter(filter: string) {
    setModeFilter(null)
    setBlocker('')
    setStateFilter(filter)
    setPage(0)
    selectTab('queue')
  }

  function togglePreview(id: number) {
    setExpandedIds(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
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
        <header className="settings-head">
          <h1>Auto-apply</h1>
          <p>Prepare, review and send applications automatically within your daily cap.</p>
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
        <header className="settings-head">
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
  const manualCount = counts.needs_manual ?? 0
  const manualLabel = `${counts.manual_live ?? 0} live · ${counts.manual_dry_run ?? 0} dry run`
  const inboxSuggestions = inbox?.counts.suggestions ?? 0
  const attentionTotal = awaitingCount + uncertainCount + inboxSuggestions
  const totalLedger =
    (counts.queued ?? 0) +
    (counts.preparing ?? 0) +
    awaitingCount +
    (counts.ready ?? 0) +
    (counts.sending ?? 0) +
    (counts.sent ?? 0) +
    (counts.dry_run_done ?? 0) +
    manualCount +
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
        ? 'Live'
        : 'Dry run'

  const activeChannelsLabel =
    settings.channels.length === 0
      ? 'No channels'
      : settings.channels
          .map(ch => (ch === 'email' ? 'Email' : settings.form_automation ? 'Website (auto)' : 'Website (manual)'))
          .join(' · ')

  const filterTabs: { value: string; label: string }[] = [
    { value: 'all', label: 'All' },
    { value: 'awaiting_approval', label: `Awaiting approval (${awaitingCount})` },
    { value: 'uncertain', label: `Check status (${uncertainCount})` },
    { value: 'needs_manual', label: `Needs manual (${manualLabel})` },
    { value: 'sent', label: `Sent (${counts.sent ?? 0})` },
    { value: 'dry_run_done', label: `Dry run (${counts.dry_run_done ?? 0})` },
    { value: 'skipped', label: `Left for you (${counts.skipped ?? 0})` },
  ]

  return <>
    <header className="settings-head auto-apply-page-head">
      <div>
        <h1>Auto-apply</h1>
        <p>Prepare, review and send well-matching applications automatically with a shared cap of up to 25 live attempts per UTC day.</p>
      </div>
      <div className="auto-apply-head-actions">
        <span className={`auto-apply-chip auto-apply-chip-${statusTone}`}>{statusLabel}</span>
        <button
          type="button"
          className={settings.enabled ? 'auto-apply-secondary-btn' : 'auto-apply-primary-btn'}
          disabled={saving}
          onClick={() => void patchSettings({ enabled: !settings.enabled }, settings.enabled ? 'Auto-apply paused' : 'Auto-apply enabled')}
        >
          {settings.enabled ? 'Turn off' : 'Enable auto-apply'}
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

    <section className="auto-apply-overview" aria-label="Auto-apply overview">
      <div className="auto-apply-stat-card">
        <div className="auto-apply-stat-head">
          <h2>Today&apos;s cap</h2>
          <span className="auto-apply-tag">{settings.require_approval ? 'Approval on' : 'Automatic'}</span>
        </div>
        <p className="auto-apply-stat-value">
          {counts.sent_today ?? 0} <span>/ {counts.daily_limit ?? settings.daily_limit}</span>
        </p>
        <p className="auto-apply-stat-meta">
          {activeChannelsLabel} · Scores {settings.min_score}–{Math.max(settings.min_score, settings.manual_score - 1)}
          {sendWindow && (
            <>
              <br />
              {sendWindow.open
                ? `Send hours: ${formatHour(sendWindow.start_hour)}–${formatHour(sendWindow.end_hour)} (${sendWindow.timezone})`
                : `Send hours: ${formatHour(sendWindow.start_hour)}–${formatHour(sendWindow.end_hour)} (${sendWindow.timezone}) · Resumes ${formatDate(sendWindow.next_open_at)}`}
            </>
          )}
        </p>
      </div>

      <div className="auto-apply-stat-card">
        <div className="auto-apply-stat-head">
          <h2>Needs attention</h2>
          {attentionTotal === 0 && <span className="auto-apply-chip auto-apply-chip-sent">All caught up</span>}
        </div>
        <p className="auto-apply-stat-value">{attentionTotal}</p>
        <div className="auto-apply-stat-links">
          {awaitingCount > 0 && (
            <button type="button" className="auto-apply-inline-pill" onClick={() => jumpToQueueFilter('awaiting_approval')}>
              {awaitingCount} awaiting approval
            </button>
          )}
          {uncertainCount > 0 && (
            <button type="button" className="auto-apply-inline-pill" onClick={() => jumpToQueueFilter('uncertain')}>
              {uncertainCount} check status
            </button>
          )}
          {inboxSuggestions > 0 && (
            <button type="button" className="auto-apply-inline-pill" onClick={() => selectTab('inbox')}>
              {inboxSuggestions} inbox {inboxSuggestions === 1 ? 'reply' : 'replies'}
            </button>
          )}
          {manualCount > 0 && (
            <button type="button" className="auto-apply-inline-pill" onClick={() => jumpToQueueFilter('needs_manual')}>
              Needs manual · {manualLabel}
            </button>
          )}
          {attentionTotal === 0 && manualCount === 0 && (
            <span className="auto-apply-stat-meta">No pending approvals, uncertain sends or reply suggestions.</span>
          )}
        </div>
      </div>

      <div className="auto-apply-stat-card">
        <div className="auto-apply-stat-head">
          <h2>{scorecard?.window_days ?? 30}-day outcomes</h2>
          <span className="auto-apply-tag">Live</span>
        </div>
        <p className="auto-apply-stat-value">
          {scorecard?.totals.sent ?? 0} <span>sent</span>
        </p>
        <p className="auto-apply-stat-meta">
          {scorecard ? (
            <>
              Confirmed: <strong>{scorecard.inbox_replies.confirmed.interview ?? 0}</strong> interviews ·{' '}
              <strong>{scorecard.inbox_replies.confirmed.rejection ?? 0}</strong> rejections ·{' '}
              <strong>{scorecard.totals.bounced ?? 0}</strong> bounced
              {(scorecard.inbox_replies.suggested.interview ?? 0) > 0 && (
                <> · {scorecard.inbox_replies.suggested.interview} unconfirmed interview</>
              )}
              <br />
              Journey interviews: Auto <strong>{scorecard.journey_comparison.auto_applied.interview ?? 0}</strong>/{scorecard.journey_comparison.auto_applied.applied ?? 0} · Manual <strong>{scorecard.journey_comparison.manual.interview ?? 0}</strong>/{scorecard.journey_comparison.manual.applied ?? 0}
            </>
          ) : (
            'Loading 30-day outcome summary…'
          )}
        </p>
      </div>
    </section>

    <div className="auto-apply-workspace-tabs" role="tablist" aria-label="Auto-apply sections">
      <button
        type="button"
        role="tab"
        aria-selected={activeTab === 'queue'}
        className={activeTab === 'queue' ? 'active' : ''}
        onClick={() => selectTab('queue')}
      >
        Queue &amp; activity
        {(awaitingCount + uncertainCount) > 0 && (
          <span className="auto-apply-tab-badge">{awaitingCount + uncertainCount}</span>
        )}
      </button>
      <button
        type="button"
        role="tab"
        aria-selected={activeTab === 'inbox'}
        className={activeTab === 'inbox' ? 'active' : ''}
        onClick={() => selectTab('inbox')}
      >
        Employer replies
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

    {activeTab === 'queue' && (
      <section className="auto-apply-tab-panel" aria-label="Auto-apply queue and activity">
        {!settings.enabled && totalLedger === 0 && (
          <div className="auto-apply-onboarding">
            <div>
              <h3>Start safely in three steps</h3>
              <ol>
                <li>Link your manual tracking sheet and mailbox under <strong>Configuration</strong> so Radius never duplicates an application.</li>
                <li>Enable auto-apply in <strong>Dry run</strong> to inspect tailored emails and PDFs before contacting any employer.</li>
                <li>Switch to <strong>Live</strong> with <strong>Approval before sending</strong> on to review each application in one click.</li>
              </ol>
            </div>
            <button type="button" className="auto-apply-primary-btn" onClick={() => selectTab('settings')}>
              Configure auto-apply
            </button>
          </div>
        )}

        <div className="auto-apply-activity auto-apply-activity-top">
          <div className="auto-apply-activity-head">
            <h3>Applications</h3>
            <div style={{ display: 'flex', alignItems: 'center', gap: '12px', flexWrap: 'wrap' }}>
              {(counts.dry_run_done ?? 0) > 0 && (
                <button
                  type="button"
                  className="auto-apply-primary-btn"
                  disabled={
                    rerunningDryRun ||
                    !settings.enabled ||
                    settings.mode !== 'live' ||
                    !liveStatus.live_allowed ||
                    Boolean(liveStatus.circuit_breaker?.paused)
                  }
                  title={
                    !settings.enabled || settings.mode !== 'live' || !liveStatus.live_allowed
                      ? 'Enable auto-apply in Live mode first to rerun dry-run applications.'
                      : liveStatus.circuit_breaker?.paused
                        ? 'Resume auto-apply from the circuit-breaker pause first.'
                        : 'Queue all eligible dry-run applications to run in live mode.'
                  }
                  onClick={() => void handleRerunDryRun()}
                >
                  {rerunningDryRun
                    ? 'Queuing dry-run…'
                    : `Rerun dry-run in live (${counts.dry_run_done})`}
                </button>
              )}
              <button
                type="button"
                className="text-button"
                disabled={loadingList}
                onClick={() => {
                  reloadActivity()
                  void refreshLiveStatus()
                  void refreshScorecard()
                }}
              >
                {loadingList ? 'Refreshing…' : 'Refresh'}
              </button>
            </div>
          </div>
          {rerunMessage && <p className="settings-note" role="status">{rerunMessage}</p>}
          <div className="auto-apply-filters" role="tablist" aria-label="Filter auto-apply activity">
            {filterTabs.map(tab => (
              <button
                key={tab.value}
                type="button"
                role="tab"
                aria-selected={stateFilter === tab.value}
                className={stateFilter === tab.value ? 'active' : ''}
                onClick={() => jumpToQueueFilter(tab.value)}
              >
                {tab.label}
              </button>
            ))}
          </div>

          {listError && <p className="settings-error" role="alert">{listError}</p>}
          {manualMode && manual && !listError && (
            <ManualQueue
              key={manualMode + String(settings.require_approval)}
              summary={manual}
              mode={manualMode}
              blocker={blocker}
              requireApproval={settings.require_approval}
              disabledReason={manualMode !== settings.mode ? 'Only the configured mode can be re-evaluated.'
                : !settings.enabled ? 'Enable auto-apply to re-evaluate these applications.'
                : manualMode === 'live' && (!liveAllowed || breaker?.paused) ? 'Live sending is locked or paused.'
                : ''}
              onFilter={(mode, reason) => {
                if (mode !== manualMode) setManual(null)
                if (mode !== manualMode || reason !== blocker) setItems([])
                setModeFilter(mode)
                setBlocker(reason)
                setPage(0)
              }}
              onRecheck={recheckManual}
            />
          )}
          {listError ? null : items.length === 0 ? (
            <p className="settings-note auto-apply-empty">{loadingList ? 'Loading applications…' : 'No auto-apply activity in this view yet.'}</p>
          ) : (
            <ul className="auto-apply-list">
              {items.map(item => {
                const reason = formatReason(item)
                const formReady = isFormReady(item)
                const notifyLabel = formatNotificationStatus(item, notifyConfigured)
                const needsAction = item.state === 'uncertain' || item.state === 'needs_manual'
                const applyLink =
                  (formReady || (needsAction && item.channel === 'form')) && isHttpUrl(item.target)
                    ? item.target.trim()
                    : null
                const canPreview =
                  item.channel === 'email' ||
                  Boolean(item.has_documents) ||
                  item.state === 'awaiting_approval' ||
                  item.state === 'sent' ||
                  item.state === 'dry_run_done' ||
                  item.state === 'uncertain' ||
                  item.state === 'failed' ||
                  (item.log?.length ?? 0) > 0
                const isExpanded = expandedIds.has(item.id)
                const previewLabel = item.channel === 'email'
                  ? item.state === 'sent'
                    ? 'View sent email'
                    : item.state === 'awaiting_approval'
                      ? 'Review email & PDFs'
                      : item.state === 'dry_run_done'
                        ? 'Preview dry run'
                        : 'Inspect email'
                  : item.state === 'sent'
                    ? 'View application'
                    : item.state === 'awaiting_approval'
                      ? 'Review PDFs'
                      : 'Inspect details'
                return (
                  <li key={item.id} className={`auto-apply-item${isExpanded ? ' is-expanded' : ''}`}>
                    <div className="auto-apply-item-row">
                      <div className="auto-apply-item-main">
                        <div className="auto-apply-item-title">
                          {item.job_id ? (
                            <a href={`/jobs/${item.job_id}`}>{item.job_title || `Job #${item.job_id}`}</a>
                          ) : (
                            <strong>{item.job_title || 'Job no longer available'}</strong>
                          )}
                          {item.company_name && <span className="auto-apply-company">{item.company_name}</span>}
                        </div>
                        <div className="auto-apply-item-meta">
                          <span className={`auto-apply-chip auto-apply-chip-${item.state}`}>
                            {formatStateLabel(item)}
                          </span>
                          <span className="auto-apply-tag">{item.channel}</span>
                          <span className="auto-apply-tag">{item.mode === 'live' ? 'live' : 'dry run'}</span>
                          {item.channel === 'email' && item.target && (
                            <span className="auto-apply-target">To: <code>{item.target}</code></span>
                          )}
                          {notifyLabel && <span className="auto-apply-tag">{notifyLabel}</span>}
                          <span className="auto-apply-time">{formatDate(item.sent_at || item.updated_at)}</span>
                        </div>
                        {(reason || applyLink) && (
                          <p className="auto-apply-reason">
                            {reason}
                            {applyLink && (
                              <>
                                {reason ? ' ' : null}
                                <a href={applyLink} target="_blank" rel="noopener noreferrer">
                                  Open apply link
                                </a>
                              </>
                            )}
                          </p>
                        )}
                      </div>
                      <div className="auto-apply-item-actions">
                        {canPreview && (
                          <button
                            type="button"
                            className="auto-apply-secondary-btn"
                            aria-expanded={isExpanded}
                            aria-controls={`auto-apply-preview-${item.id}`}
                            onClick={() => togglePreview(item.id)}
                          >
                            {isExpanded ? 'Hide preview' : previewLabel}
                          </button>
                        )}
                        {item.state === 'awaiting_approval' && (
                          <>
                            <button
                              type="button"
                              disabled={approvingId === item.id}
                              title={item.channel === 'form'
                                ? 'Approves the prepared PDFs and an automated website submission attempt (answers to site-specific questions are filled when the portal opens)'
                                : 'Approves the prepared email and PDFs for live sending'}
                              onClick={() => void handleApprove(item.id)}
                            >
                              {approvingId === item.id ? 'Approving…' : 'Approve & send'}
                            </button>
                            <button
                              type="button"
                              className="auto-apply-secondary-btn"
                              disabled={resolvingId === item.id}
                              onClick={() => void handleResolve(item.id, 'skipped', false)}
                            >
                              Skip
                            </button>
                          </>
                        )}
                        {needsAction && (
                          <>
                            <button
                              type="button"
                              disabled={resolvingId === item.id}
                              onClick={() => void handleResolve(item.id, 'sent')}
                            >
                              Mark as sent
                            </button>
                            {item.state === 'uncertain' || item.send_attempted ? (
                              confirmNotSentId === item.id ? (
                                <>
                                  <button
                                    type="button"
                                    className="auto-apply-secondary-btn"
                                    disabled={resolvingId === item.id}
                                    onClick={() => void handleResolve(item.id, 'skipped', true)}
                                  >
                                    Confirm: didn&apos;t go out
                                  </button>
                                  <button
                                    type="button"
                                    className="text-button"
                                    disabled={resolvingId === item.id}
                                    onClick={() => setConfirmNotSentId(null)}
                                  >
                                    Cancel
                                  </button>
                                </>
                              ) : (
                                <button
                                  type="button"
                                  className="auto-apply-secondary-btn"
                                  disabled={resolvingId === item.id}
                                  onClick={() => setConfirmNotSentId(item.id)}
                                >
                                  Didn&apos;t go out — allow again?
                                </button>
                              )
                            ) : (
                              <button
                                type="button"
                                className="auto-apply-secondary-btn"
                                disabled={resolvingId === item.id}
                                onClick={() => void handleResolve(item.id, 'skipped', false)}
                              >
                                Skip
                              </button>
                            )}
                          </>
                        )}
                      </div>
                    </div>
                    {isExpanded && (
                      <div id={`auto-apply-preview-${item.id}`} className="auto-apply-item-preview">
                        <AutoApplicationPreview ledgerId={item.id} />
                      </div>
                    )}
                  </li>
                )
              })}
            </ul>
          )}

          {total > pageSize && (
            <div className="auto-apply-pager">
              <button
                type="button"
                disabled={page === 0 || loadingList}
                onClick={() => setPage(prev => Math.max(0, prev - 1))}
              >
                Previous
              </button>
              <span className="settings-note">
                Showing {offset + 1}–{Math.min(offset + pageSize, total)} of {total}
              </span>
              <button
                type="button"
                disabled={offset + pageSize >= total || loadingList}
                onClick={() => setPage(prev => prev + 1)}
              >
                Next
              </button>
            </div>
          )}
        </div>
      </section>
    )}

    {activeTab === 'inbox' && (
      <section className="auto-apply-tab-panel" aria-label="Employer replies inbox">
        <AutoApplyInbox
          inboxStatus={inbox}
          onChanged={handleInboxChanged}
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
                  ? 'Radius polls new mail every 5 minutes and classifies replies in Employer replies.'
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
