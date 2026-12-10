import { useCallback, useEffect, useRef, useState } from 'react'
import AutoApplyInbox, { type EmailKind, type InboxStatusData } from './AutoApplyInbox'
import { SkeletonBlock, SkeletonLine } from './Skeleton'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type AutoApplyMode = 'dry_run' | 'live'
type Channel = 'email' | 'form'
type LedgerState =
  | 'queued'
  | 'preparing'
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
  channels: Channel[]
  sheet_url: string | null
  sheet_interval_minutes: number
  inbox_enabled?: boolean
  settings_version?: number
  updated_at: string | null
}

type AutoApplyLiveStatus = {
  live_allowed: boolean
  smtp: { configured: boolean }
  notify?: { configured: boolean; recipient_configured?: boolean; recipient_owned?: boolean }
  inbox?: InboxStatusData
  sheet: {
    configured: boolean
    last_import_at: string | null
    last_attempt_at: string | null
    last_error: string | null
    row_count: number
    generation?: number
    imported_current_url?: boolean
  }
  counts: Record<string, number>
}

type AutoApplyStatusResponse = AutoApplyLiveStatus & {
  settings: AutoApplySettingsData
}

type TimelineEmail = {
  id: number
  kind: EmailKind
  label: string
  subject: string
  from_address: string
  received_at: string
  snippet: string
  confidence: number
  applied: boolean
  can_undo: boolean
  resolved_by: 'auto' | 'user'
}

type NotificationStatus = 'sent' | 'skipped' | 'pending' | 'not_configured' | 'failed'

type AutoApplicationItem = {
  id: number
  profile_id: number
  job_id: number | null
  job_title: string | null
  company_name: string | null
  job_url: string | null
  vacancy_key: string
  company_keys: string[]
  channel: Channel
  target: string
  mode: AutoApplyMode
  state: LedgerState
  send_attempted?: boolean
  reason: string | null
  attempts: number
  created_at: string
  updated_at: string
  sent_at: string | null
  notified_at?: string | null
  notify_skipped?: boolean
  notify_attempts?: number
  notification_status?: NotificationStatus | null
  emails?: TimelineEmail[]
}

const STATE_LABELS: Record<LedgerState, string> = {
  queued: 'Queued',
  preparing: 'Preparing',
  ready: 'Ready',
  sending: 'Sending',
  sent: 'Sent',
  dry_run_done: 'Dry run',
  needs_manual: 'Needs manual',
  failed: 'Failed',
  skipped: 'Left for you',
  uncertain: 'Check status',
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
  if (item.reason === 'form_ready') {
    return 'Web-form application — open the apply link to complete manually.'
  }
  if (item.reason === 'sheet_stale') {
    return 'Waiting for a fresh import of your manual-applications sheet.'
  }
  return item.reason
}

function formatDate(iso: string | null): string {
  if (!iso) return 'Never'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

function extractLiveStatus(data: AutoApplyStatusResponse): AutoApplyLiveStatus {
  return {
    live_allowed: data.live_allowed ?? false,
    smtp: data.smtp,
    notify: data.notify,
    inbox: data.inbox,
    sheet: data.sheet,
    counts: data.counts,
  }
}

export default function AutoApplySettings() {
  // Item 11: Keep editable settings form state separate from live status/counts refreshes.
  const [savedSettings, setSavedSettings] = useState<AutoApplySettingsData | null>(null)
  const [liveStatus, setLiveStatus] = useState<AutoApplyLiveStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [saving, setSaving] = useState(false)
  const [saveMessage, setSaveMessage] = useState('')
  const [saveError, setSaveError] = useState('')

  const [minScore, setMinScore] = useState('60')
  const [manualScore, setManualScore] = useState('85')
  const [dailyLimit, setDailyLimit] = useState('5')
  const [sheetUrl, setSheetUrl] = useState('')
  const [sheetInterval, setSheetInterval] = useState('30')
  const [importing, setImporting] = useState(false)
  const [importMessage, setImportMessage] = useState('')
  const [importError, setImportError] = useState('')

  const [items, setItems] = useState<AutoApplicationItem[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(0)
  const [stateFilter, setStateFilter] = useState<string>('all')
  const [listReloadKey, setListReloadKey] = useState(0)
  const [loadingList, setLoadingList] = useState(false)
  const [resolvingId, setResolvingId] = useState<number | null>(null)
  const [confirmNotSentId, setConfirmNotSentId] = useState<number | null>(null)
  const [activityError, setActivityError] = useState('')
  const statusAbortRef = useRef<AbortController | null>(null)
  const pageSize = 20
  const offset = page * pageSize

  const syncAllFormFields = useCallback((settings: AutoApplySettingsData) => {
    setMinScore(String(settings.min_score))
    setManualScore(String(settings.manual_score))
    setDailyLimit(String(settings.daily_limit))
    setSheetUrl(settings.sheet_url ?? '')
    setSheetInterval(String(settings.sheet_interval_minutes))
  }, [])

  // Initial mount fetch: loads both settings (initializing the form once) and live status/counts.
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

  // Item 11: Refresh ONLY status, inbox/sheet status, and counts — never touches settings or form inputs.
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
      // Keep previous live status on abort or transient network error.
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    void loadInitial(controller.signal)
    return () => {
      controller.abort()
      statusAbortRef.current?.abort()
    }
  }, [loadInitial])

  // Activity list fetch is keyed on (stateFilter, page, listReloadKey) with its own AbortController.
  useEffect(() => {
    const controller = new AbortController()
    setLoadingList(true)
    const params = new URLSearchParams({ offset: String(page * pageSize), limit: String(pageSize) })
    if (stateFilter !== 'all') params.set('state', stateFilter)
    fetch(`${API}/api/v1/auto-apply/applications?${params.toString()}`, {
      cache: 'no-store',
      signal: controller.signal,
    })
      .then(response => {
        if (!response.ok) throw new Error()
        return response.json() as Promise<{ items: AutoApplicationItem[]; total: number }>
      })
      .then(data => {
        setItems(data.items ?? [])
        setTotal(data.total ?? 0)
      })
      .catch(() => {
        // Keep previous list on abort or transient read errors.
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoadingList(false)
      })
    return () => controller.abort()
  }, [stateFilter, page, listReloadKey])

  const reloadActivity = useCallback(() => {
    setListReloadKey(prev => prev + 1)
  }, [])

  const handleInboxChanged = useCallback(async () => {
    reloadActivity()
    await refreshLiveStatus()
  }, [reloadActivity, refreshLiveStatus])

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
      // Sync ONLY the fields explicitly saved in this patch so unsaved inputs in other forms stay intact.
      if ('min_score' in patch) setMinScore(String(parsed.settings.min_score))
      if ('manual_score' in patch) setManualScore(String(parsed.settings.manual_score))
      if ('daily_limit' in patch) setDailyLimit(String(parsed.settings.daily_limit))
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
      setImportMessage(`Imported ${data.imported} rows (${data.matched} matched to Radius jobs).`)
      await refreshLiveStatus()
    } catch (error) {
      setImportError(error instanceof Error ? error.message : 'Sheet import failed.')
      await refreshLiveStatus()
    } finally {
      setImporting(false)
    }
  }

  async function handleResolve(id: number, resolution: 'sent' | 'skipped', confirmNotSent = false) {
    setResolvingId(id)
    setActivityError('')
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
      }
    } finally {
      setResolvingId(null)
    }
  }

  async function handleUndoEmail(emailId: number) {
    setActivityError('')
    const response = await fetch(`${API}/api/v1/auto-apply/inbox/${emailId}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ undo: true }),
    })
    if (response.ok) {
      reloadActivity()
      await refreshLiveStatus()
    } else {
      const data = await response.json().catch(() => null)
      setActivityError(typeof data?.detail === 'string' ? data.detail : 'Could not undo email effect.')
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
    return <div className="auto-apply-loading" aria-busy="true">
      <SkeletonBlock width={280} height={36} radius={8} />
      <SkeletonLine width={340} height={14} />
    </div>
  }

  if (!savedSettings || !liveStatus) {
    return <p className="settings-error" role="alert">
      {loadError || 'Auto-apply settings are unavailable.'}{' '}
      <button type="button" className="text-button" onClick={() => void loadInitial()}>Retry</button>
    </p>
  }

  const settings = savedSettings
  const { smtp, notify, inbox, sheet, counts } = liveStatus
  const liveAllowed = liveStatus.live_allowed
  const notifyConfigured = Boolean(notify?.configured)
  const thresholdsDirty =
    Number(minScore) !== settings.min_score ||
    Number(manualScore) !== settings.manual_score ||
    Number(dailyLimit) !== settings.daily_limit
  const sheetDirty =
    sheetUrl.trim() !== (settings.sheet_url ?? '') ||
    Number(sheetInterval) !== settings.sheet_interval_minutes

  const filterTabs: { value: string; label: string }[] = [
    { value: 'all', label: 'All' },
    { value: 'uncertain', label: `Check status (${counts.uncertain ?? 0})` },
    { value: 'needs_manual', label: `Needs manual (${counts.needs_manual ?? 0})` },
    { value: 'sent', label: `Sent (${counts.sent ?? 0})` },
    { value: 'dry_run_done', label: `Dry run (${counts.dry_run_done ?? 0})` },
    { value: 'skipped', label: `Left for you (${counts.skipped ?? 0})` },
  ]

  return <>
    <div className="settings-row">
      <div className="settings-row-label">
        <h3>Enable auto-apply</h3>
        <p>Opt-in automatic applications for well-matching non-LinkedIn jobs. When off, Radius only imports your manual tracking sheet.</p>
      </div>
      <div className="settings-row-control">
        <label className="settings-check">
          <input
            type="checkbox"
            checked={settings.enabled}
            disabled={saving}
            onChange={event => void patchSettings({ enabled: event.target.checked })}
          />
          {settings.enabled ? 'Auto-apply is enabled' : 'Auto-apply is off'}
        </label>
        <p className="settings-note">
          Live sends today (UTC): <strong>{counts.sent_today ?? 0} / {counts.daily_limit ?? settings.daily_limit}</strong>
        </p>
      </div>
    </div>

    <div className="settings-row">
      <div className="settings-row-label">
        <h3 id="auto-apply-mode-heading">Mode</h3>
        <p>Dry run prepares documents and previews email sends without contacting SMTP. Live mode sends email applications automatically. In both modes, web-form jobs go straight to Open to complete (auto-apply never opens employer pages or submits web forms in v1).</p>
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
            Web form reminders
          </label>
        </div>
        {settings.channels.includes('form') && (
          <p className="settings-note">
            Auto-apply does not open or submit web forms in v1. Form-only jobs are marked <strong>Open to complete</strong> with their apply link (and included in a digest email when notifications are configured).
          </p>
        )}
      </div>
    </div>

    <div className="settings-row">
      <div className="settings-row-label">
        <h3>Score band &amp; daily limit</h3>
        <p>Auto-apply targets matches between the minimum score and manual threshold. Very fitting matches at or above the manual threshold stay for you.</p>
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
              max={100}
              value={dailyLimit}
              disabled={saving}
              onChange={event => setDailyLimit(event.target.value)}
            />
          </label>
          <button type="submit" disabled={saving || !thresholdsDirty}>
            {saving ? 'Saving…' : 'Save'}
          </button>
        </form>
        {saveMessage && <span className="settings-saved" role="status">{saveMessage}</span>}
        {saveError && <p className="settings-error" role="alert">{saveError}</p>}
      </div>
    </div>

    <div className="settings-row">
      <div className="settings-row-label">
        <h3>Application mailbox</h3>
        <p>Configured on the server via <code>RADIUS_APPLY_SMTP_*</code> and <code>RADIUS_APPLY_IMAP_*</code> environment variables. Credentials are never stored in the database; IMAP access is strictly read-only.</p>
      </div>
      <div className="settings-row-control">
        <div className="auto-apply-mailbox">
          <span className={`auto-apply-chip auto-apply-chip-${smtp.configured ? 'sent' : 'skipped'}`}>
            {smtp.configured ? 'SMTP configured' : 'SMTP not configured'}
          </span>
        </div>
        <div className="auto-apply-mailbox">
          <span className={`auto-apply-chip auto-apply-chip-${notifyConfigured ? 'sent' : 'skipped'}`}>
            {notifyConfigured ? 'Form-ready notifications configured' : 'Form-ready notifications not configured'}
          </span>
        </div>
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
            checked={Boolean(settings.inbox_enabled)}
            disabled={saving}
            onChange={event => void patchSettings({ inbox_enabled: event.target.checked })}
          />
          Read employer replies
        </label>
        <p className="settings-note">
          {settings.inbox_enabled
            ? 'Radius reads new mail in the application inbox every 5 minutes and asks the model to check decisions.'
            : 'Off: Radius never connects to the inbox and never sends mail text to the model, even when IMAP is configured.'}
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
            Reminders are off: <code>RADIUS_AUTO_APPLY_NOTIFY_TO</code> must be your own address (<code>RADIUS_APPLY_FROM</code>, one of <code>RADIUS_APPLY_ADDRESS_ALIASES</code>, or the email in your profile).
          </p>
        )}
        {!notifyConfigured && !(notify?.recipient_configured && notify.recipient_owned === false) && (
          <p className="settings-note">
            Set <code>RADIUS_AUTO_APPLY_NOTIFY_TO</code> (your own mailbox, together with SMTP) to receive digest emails when web-form applications are waiting for you to complete.
          </p>
        )}
        {!inbox?.configured && (
          <p className="settings-note">
            Set <code>RADIUS_APPLY_IMAP_HOST</code> (user and password default to SMTP) to poll employer replies every 5 minutes.
          </p>
        )}
      </div>
    </div>

    <div className="settings-row">
      <div className="settings-row-label">
        <h3>Manual applications sheet</h3>
        <p>Read-only Google Sheets link (“anyone with the link can view”). Imported rows prevent duplicate applications and count toward Journey momentum. Notes/Salary columns are discarded.</p>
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

    <div className="auto-apply-activity">
      <div className="auto-apply-activity-head">
        <h3>Auto-apply activity</h3>
        <button
          type="button"
          className="text-button"
          disabled={loadingList}
          onClick={() => {
            reloadActivity()
            void refreshLiveStatus()
          }}
        >
          {loadingList ? 'Refreshing…' : 'Refresh'}
        </button>
      </div>
      <div className="auto-apply-filters" role="tablist" aria-label="Filter auto-apply activity">
        {filterTabs.map(tab => (
          <button
            key={tab.value}
            type="button"
            role="tab"
            aria-selected={stateFilter === tab.value}
            className={stateFilter === tab.value ? 'active' : ''}
            onClick={() => {
              setStateFilter(tab.value)
              setPage(0)
            }}
          >
            {tab.label}
          </button>
        ))}
      </div>

      {activityError && <p className="settings-error" role="alert">{activityError}</p>}

      {items.length === 0 ? (
        <p className="settings-note auto-apply-empty">No auto-apply activity in this view yet.</p>
      ) : (
        <ul className="auto-apply-list">
          {items.map(item => {
            const reason = formatReason(item)
            const formReady = isFormReady(item)
            const notifyLabel = formatNotificationStatus(item, notifyConfigured)
            const applyLink = formReady && isHttpUrl(item.target) ? item.target.trim() : null
            const needsAction = item.state === 'uncertain' || item.state === 'needs_manual'
            return (
              <li key={item.id} className="auto-apply-item">
                <div className="auto-apply-item-main">
                  <div className="auto-apply-item-title">
                    {item.job_id ? (
                      <a href={`/jobs/${item.job_id}`}>{item.job_title || `Job #${item.job_id}`}</a>
                    ) : (
                      <strong>{item.job_title || item.vacancy_key}</strong>
                    )}
                    {item.company_name && <span className="auto-apply-company">{item.company_name}</span>}
                  </div>
                  <div className="auto-apply-item-meta">
                    <span className={`auto-apply-chip auto-apply-chip-${item.state}`}>
                      {formatStateLabel(item)}
                    </span>
                    <span className="auto-apply-tag">{item.channel}</span>
                    <span className="auto-apply-tag">{item.mode === 'live' ? 'live' : 'dry run'}</span>
                    {notifyLabel && <span className="auto-apply-tag">{notifyLabel}</span>}
                    <span className="auto-apply-time">{formatDate(item.sent_at || item.updated_at)}</span>
                  </div>
                  {reason && (
                    <p className="auto-apply-reason">
                      {reason}
                      {applyLink && (
                        <>
                          {' '}
                          <a href={applyLink} target="_blank" rel="noopener noreferrer">
                            Open apply link
                          </a>
                        </>
                      )}
                    </p>
                  )}
                  {item.emails && item.emails.length > 0 && (
                    <ul className="auto-apply-timeline" aria-label="Email timeline">
                      {item.emails.map(mail => (
                        <li key={mail.id} className="auto-apply-timeline-entry">
                          <span className={`auto-apply-chip auto-apply-inbox-chip-${mail.kind}`}>
                            {mail.label}
                          </span>
                          <span className="auto-apply-timeline-subject">{mail.subject || mail.from_address}</span>
                          <span className="auto-apply-time">{formatDate(mail.received_at)}</span>
                          {mail.can_undo && (
                            <button
                              type="button"
                              className="text-button"
                              onClick={() => void handleUndoEmail(mail.id)}
                            >
                              Not right?
                            </button>
                          )}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
                {needsAction && (
                  <div className="auto-apply-item-actions">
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

    <AutoApplyInbox
      inboxStatus={inbox}
      onChanged={handleInboxChanged}
    />
  </>
}
