import { useCallback, useEffect, useState } from 'react'
import { SkeletonBlock, SkeletonLine } from '../Skeleton'
import { missingFormFields, type Profile, type WebFormField } from '../profile'
import { sheetImportMessage } from '../sheetImport'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

export type AutoApplyMode = 'dry_run' | 'live'
export type Channel = 'email' | 'form'

export type InboxStatusData = {
  configured: boolean
  enabled: boolean
  folder: string | null
  last_poll_at: string | null
  last_attempt_at: string | null
  last_error: string | null
  counts: { suggestions: number; total: number }
}

export type AutoApplySettingsData = {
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

export type CircuitBreakerStatus = {
  paused: boolean
  paused_at: string | null
  reason: string | null
  threshold: number
}

export type SendWindowStatus = {
  start_hour: number
  end_hour: number
  timezone: string
  open: boolean
  next_open_at: string | null
}

export type AutoApplyLiveStatus = {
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

export type AutoApplyStatusResponse = AutoApplyLiveStatus & {
  settings: AutoApplySettingsData
}

export function extractLiveStatus(data: AutoApplyStatusResponse): AutoApplyLiveStatus {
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

export function formatAutoApplyDate(iso: string | null): string {
  if (!iso) return 'Never'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' })
}

export function autoApplyStatusMeta(
  settings: AutoApplySettingsData,
  breaker?: CircuitBreakerStatus,
): { tone: string; label: string } {
  const tone = breaker?.paused
    ? 'failed'
    : !settings.enabled
      ? 'skipped'
      : settings.mode === 'live'
        ? 'sent'
        : 'dry_run_done'
  const label = breaker?.paused
    ? 'Paused (safety)'
    : !settings.enabled
      ? 'Off'
      : settings.mode === 'live'
        ? settings.require_approval
          ? 'Live · approval on'
          : 'Live · automatic'
        : 'Dry run'
  return { tone, label }
}

const webFormFieldLabels: Record<WebFormField, string> = {
  postal_code: 'Postal code',
  house_number: 'House number',
  birth_date: 'Date of birth',
  notice_period: 'Notice period',
}

export function WebFormReadiness({ profile }: { profile: Profile | null }) {
  const missing = profile ? missingFormFields(profile) : []
  if (!profile || missing.length === 0) return null
  return (
    <div className="settings-row">
      <div className="settings-row-label">
        <h3>Unlock more web forms</h3>
        <p>Portals such as Brunel, metafinanz and REWAG ask for details your profile doesn’t have yet.</p>
      </div>
      <div className="settings-row-control">
        <div className="auto-apply-mailbox">
          {missing.map(field => (
            <span key={field} className="auto-apply-chip auto-apply-chip-skipped">{webFormFieldLabels[field]}</span>
          ))}
        </div>
        <a className="settings-inline-link" href={`/profile/${profile.id}/edit#profile-details`}>
          Add in Profile <span aria-hidden="true">→</span>
        </a>
      </div>
    </div>
  )
}

type AutoApplyConfigPanelProps = {
  profile?: Profile | null
  settings: AutoApplySettingsData
  liveStatus: AutoApplyLiveStatus
  saving: boolean
  saveMessage: string
  saveError: string
  minScore: string
  manualScore: string
  dailyLimit: string
  digestInterval: string
  sendingDigest: boolean
  digestMessage: string
  digestError: string
  sheetUrl: string
  sheetInterval: string
  importing: boolean
  importMessage: string
  importError: string
  onMinScoreChange: (value: string) => void
  onManualScoreChange: (value: string) => void
  onDailyLimitChange: (value: string) => void
  onDigestIntervalChange: (value: string) => void
  onSheetUrlChange: (value: string) => void
  onSheetIntervalChange: (value: string) => void
  onPatchSettings: (patch: Record<string, unknown>, feedback?: string) => Promise<void>
  onToggleChannel: (channel: Channel, checked: boolean) => void
  onSendDigestNow: () => Promise<void>
  onImportNow: () => Promise<void>
  onRerunDryRun?: () => Promise<void>
  rerunningDryRun?: boolean
  rerunMessage?: string
}

export function AutoApplyConfigPanel({
  profile = null,
  settings,
  liveStatus,
  saving,
  saveMessage,
  saveError,
  minScore,
  manualScore,
  dailyLimit,
  digestInterval,
  sendingDigest,
  digestMessage,
  digestError,
  sheetUrl,
  sheetInterval,
  importing,
  importMessage,
  importError,
  onMinScoreChange,
  onManualScoreChange,
  onDailyLimitChange,
  onDigestIntervalChange,
  onSheetUrlChange,
  onSheetIntervalChange,
  onPatchSettings,
  onToggleChannel,
  onSendDigestNow,
  onImportNow,
  onRerunDryRun,
  rerunningDryRun = false,
  rerunMessage = '',
}: AutoApplyConfigPanelProps) {
  const { smtp, sent_copy: sentCopy, notify, inbox, sheet, counts, send_window: sendWindow, circuit_breaker: breaker } = liveStatus
  const liveAllowed = liveStatus.live_allowed
  const notifyConfigured = Boolean(notify?.configured)
  const dryRunDoneCount = counts.dry_run_done ?? 0
  const usedToday = counts.used_today ?? 0
  const manualToday = counts.manual_today ?? 0
  const dailyCap = Math.max(1, counts.daily_limit ?? settings.daily_limit)
  const thresholdsDirty =
    Number(minScore) !== settings.min_score ||
    Number(manualScore) !== settings.manual_score ||
    Number(dailyLimit) !== settings.daily_limit
  const digestDirty = Number(digestInterval) !== (settings.digest_interval_hours ?? 12)
  const sheetDirty =
    sheetUrl.trim() !== (settings.sheet_url ?? '') ||
    Number(sheetInterval) !== settings.sheet_interval_minutes

  const modeHeadingId = 'settings-auto-apply-mode-heading'

  return (
    <div className="auto-apply-config">
      {saveMessage && <p className="settings-saved" role="status">{saveMessage}</p>}
      {saveError && <p className="settings-error" role="alert">{saveError}</p>}

      <section className="settings-subsection" aria-labelledby="settings-aa-safety-heading">
        <h3 id="settings-aa-safety-heading" className="settings-subsection-title">Automation &amp; safety</h3>
        <div className="settings-row">
          <div className="settings-row-label">
            <h3 id={modeHeadingId}>Mode &amp; channels</h3>
            <p>Dry run prepares documents and previews applications without contacting employers. Live mode submits by email or website between 07:00 and 22:00 within the shared daily cap. Sent applications appear under <strong>Applied</strong> in Journey; anything needing manual intervention appears in <strong>To review</strong>.</p>
          </div>
          <div className="settings-row-control">
            <div className="settings-segmented" role="radiogroup" aria-labelledby={modeHeadingId}>
              <button
                type="button"
                role="radio"
                aria-checked={settings.mode === 'dry_run'}
                disabled={saving}
                onClick={() => void onPatchSettings({ mode: 'dry_run' })}
              >
                Dry run
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={settings.mode === 'live'}
                disabled={saving || !liveAllowed}
                title={!liveAllowed ? 'Set RADIUS_AUTO_APPLY_LIVE=1 on the server to enable live mode' : undefined}
                onClick={() => void onPatchSettings({ mode: 'live' })}
              >
                Live
              </button>
            </div>
            {!liveAllowed && (
              <p className="settings-note">
                Live sends are locked on the server. Set <code>RADIUS_AUTO_APPLY_LIVE=1</code> in the server environment to permit live mode.
              </p>
            )}
            <p className="settings-note">
              Today: <strong>{usedToday}/{dailyCap}</strong> live applications
              {manualToday > 0 && ` (${manualToday} ${manualToday === 1 ? 'needs' : 'need'} you)`}
              {sendWindow && (
                <>
                  {' · '}
                  {sendWindow.open
                    ? `Sending hours ${String(sendWindow.start_hour).padStart(2, '0')}:00–${String(sendWindow.end_hour).padStart(2, '0')}:00`
                    : `Sending resumes ${formatAutoApplyDate(sendWindow.next_open_at)}`}
                </>
              )}
            </p>
            {dryRunDoneCount > 0 && onRerunDryRun && (
              <div className="auto-apply-mailbox">
                <button
                  type="button"
                  className="auto-apply-secondary-btn"
                  disabled={rerunningDryRun || saving || !settings.enabled || settings.mode !== 'live' || !liveAllowed || Boolean(breaker?.paused)}
                  onClick={() => void onRerunDryRun()}
                >
                  {rerunningDryRun ? 'Queuing…' : `Rerun dry-run in live (${dryRunDoneCount})`}
                </button>
              </div>
            )}
            {rerunMessage && <p className="settings-note" role="status">{rerunMessage}</p>}
            <div className="auto-apply-channels">
              <label className="settings-check">
                <input
                  type="checkbox"
                  checked={settings.channels.includes('email')}
                  disabled={saving}
                  onChange={event => onToggleChannel('email', event.target.checked)}
                />
                Email channel
              </label>
              <label className="settings-check">
                <input
                  type="checkbox"
                  checked={settings.channels.includes('form')}
                  disabled={saving}
                  onChange={event => onToggleChannel('form', event.target.checked)}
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
                    onChange={event => void onPatchSettings({ form_automation: event.target.checked })}
                  />
                  Allow automatic website submission, required account creation, and required terms / privacy consent
                </label>
                <p className="settings-note">
                  CAPTCHAs, verification codes and missing facts pause the job for you in <strong>To review</strong>. Optional marketing stays off. With this off, website jobs stay in <strong>To review</strong> with documents ready to complete.
                </p>
              </div>
            )}
          </div>
        </div>

        <WebFormReadiness profile={profile} />

        <div className="settings-row">
          <div className="settings-row-label">
            <h3>Approval before sending</h3>
            <p>Hold prepared live applications in <strong>To review</strong> so you can inspect or edit them before clicking Approve &amp; send.</p>
          </div>
          <div className="settings-row-control">
            <label className="settings-check">
              <input
                type="checkbox"
                checked={settings.require_approval ?? false}
                disabled={saving}
                onChange={event => void onPatchSettings({ require_approval: event.target.checked })}
              />
              Review and approve each live application before sending
            </label>
            <p className="settings-note">
              Turning this off later never auto-sends applications already waiting for your approval.
            </p>
          </div>
        </div>
      </section>

      <section className="settings-subsection" aria-labelledby="settings-aa-targeting-heading">
        <h3 id="settings-aa-targeting-heading" className="settings-subsection-title">Targeting &amp; pace</h3>
        <div className="settings-row">
          <div className="settings-row-label">
            <h3>Score band &amp; daily limit</h3>
            <p>Auto-apply targets eligible matches between the minimum score and manual threshold. Very fitting matches at or above the manual threshold stay for you. The daily limit counts sent applications and those that could not be sent and need you. It resets at midnight UTC.</p>
          </div>
          <div className="settings-row-control">
            <form
              className="auto-apply-thresholds"
              onSubmit={event => {
                event.preventDefault()
                void onPatchSettings({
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
                  onChange={event => onMinScoreChange(event.target.value)}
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
                  onChange={event => onManualScoreChange(event.target.value)}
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
                  onChange={event => onDailyLimitChange(event.target.value)}
                />
              </label>
              <button type="submit" disabled={saving || !thresholdsDirty}>
                {saving ? 'Saving…' : 'Save'}
              </button>
            </form>
          </div>
        </div>
      </section>

      <section className="settings-subsection" aria-labelledby="settings-aa-mailbox-heading">
        <h3 id="settings-aa-mailbox-heading" className="settings-subsection-title">Mailbox, digests &amp; replies</h3>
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
                <span className="settings-note">Last digest: {formatAutoApplyDate(notify.last_sent_at)}</span>
              )}
            </div>
            <form
              className="settings-inline-form"
              onSubmit={event => {
                event.preventDefault()
                void onPatchSettings({ digest_interval_hours: Number(digestInterval) }, 'Digest schedule saved')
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
                  onChange={event => onDigestIntervalChange(event.target.value)}
                />
              </label>
              <button type="submit" disabled={saving || sendingDigest || !digestDirty}>Save</button>
              <button
                type="button"
                className="auto-apply-secondary-btn"
                disabled={sendingDigest || saving || !notifyConfigured || !settings.enabled}
                onClick={() => void onSendDigestNow()}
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
                <span className="settings-note">Last poll: {formatAutoApplyDate(inbox.last_poll_at)}</span>
              )}
            </div>
            <label className="settings-check">
              <input
                type="checkbox"
                checked={settings.inbox_enabled}
                disabled={saving}
                onChange={event => void onPatchSettings({ inbox_enabled: event.target.checked })}
              />
              Read employer replies
            </label>
            <p className="settings-note">
              {settings.inbox_enabled
                ? 'Radius polls new mail every 5 minutes and shows matched replies on each role in Journey.'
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

      <section className="settings-subsection" aria-labelledby="settings-aa-sheet-heading">
        <h3 id="settings-aa-sheet-heading" className="settings-subsection-title">Manual applications sheet</h3>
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
                void onPatchSettings({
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
                onChange={event => onSheetUrlChange(event.target.value)}
              />
              <input
                type="number"
                aria-label="Import interval in minutes"
                className="auto-apply-interval"
                min={5}
                max={1440}
                value={sheetInterval}
                disabled={saving || importing}
                onChange={event => onSheetIntervalChange(event.target.value)}
                title="Import interval (minutes)"
              />
              <button type="submit" disabled={saving || importing || !sheetDirty}>Save</button>
              <button
                type="button"
                className="auto-apply-secondary-btn"
                disabled={importing || saving || !sheetUrl.trim()}
                onClick={() => void onImportNow()}
              >
                {importing ? 'Importing…' : 'Import now'}
              </button>
            </form>
            <p className="settings-note">
              {sheet.configured
                ? `${sheet.row_count} imported row${sheet.row_count === 1 ? '' : 's'} · Last import: ${formatAutoApplyDate(sheet.last_import_at)}`
                : 'No sheet linked yet.'}
            </p>
            {importMessage && <span className="settings-saved" role="status">{importMessage}</span>}
            {(importError || sheet.last_error) && (
              <p className="settings-error" role="alert">{importError || sheet.last_error}</p>
            )}
          </div>
        </div>
      </section>
    </div>
  )
}

export function AutoApplySettingsSection() {
  const [savedSettings, setSavedSettings] = useState<AutoApplySettingsData | null>(null)
  const [liveStatus, setLiveStatus] = useState<AutoApplyLiveStatus | null>(null)
  const [profile, setProfile] = useState<Profile | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [saving, setSaving] = useState(false)
  const [saveMessage, setSaveMessage] = useState('')
  const [saveError, setSaveError] = useState('')
  const [resuming, setResuming] = useState(false)
  const [rerunningDryRun, setRerunningDryRun] = useState(false)
  const [rerunMessage, setRerunMessage] = useState('')
  const [actionError, setActionError] = useState('')

  const [minScore, setMinScore] = useState('60')
  const [manualScore, setManualScore] = useState('85')
  const [dailyLimit, setDailyLimit] = useState('25')
  const [digestInterval, setDigestInterval] = useState('12')
  const [sendingDigest, setSendingDigest] = useState(false)
  const [digestMessage, setDigestMessage] = useState('')
  const [digestError, setDigestError] = useState('')
  const [sheetUrl, setSheetUrl] = useState('')
  const [sheetInterval, setSheetInterval] = useState('30')
  const [importing, setImporting] = useState(false)
  const [importMessage, setImportMessage] = useState('')
  const [importError, setImportError] = useState('')

  const syncFields = useCallback((settings: AutoApplySettingsData) => {
    setMinScore(String(settings.min_score))
    setManualScore(String(settings.manual_score))
    setDailyLimit(String(settings.daily_limit))
    setDigestInterval(String(settings.digest_interval_hours ?? 12))
    setSheetUrl(settings.sheet_url ?? '')
    setSheetInterval(String(settings.sheet_interval_minutes))
  }, [])

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const response = await fetch(`${API}/api/v1/auto-apply`, { cache: 'no-store', signal })
      if (!response.ok) throw new Error('Could not load auto-apply settings.')
      const data: AutoApplyStatusResponse = await response.json()
      setSavedSettings(data.settings)
      setLiveStatus(extractLiveStatus(data))
      syncFields(data.settings)
      setLoadError('')
    } catch (error) {
      if (!signal?.aborted) {
        setLoadError(error instanceof Error ? error.message : 'Could not load auto-apply settings.')
      }
    } finally {
      if (!signal?.aborted) setLoading(false)
    }
  }, [syncFields])

  useEffect(() => {
    const controller = new AbortController()
    void load(controller.signal)
    return () => controller.abort()
  }, [load])

  useEffect(() => {
    const controller = new AbortController()
    fetch(`${API}/api/v1/profiles`, { cache: 'no-store', signal: controller.signal })
      .then(async response => {
        if (!response.ok) return
        const data: { items: Profile[] } = await response.json()
        setProfile(data.items[0] ?? null)
      })
      .catch(() => {
        if (!controller.signal.aborted) setProfile(null)
      })
    return () => controller.abort()
  }, [])

  const refreshLiveStatus = useCallback(async () => {
    try {
      const response = await fetch(`${API}/api/v1/auto-apply`, { cache: 'no-store' })
      if (!response.ok) return
      const data: AutoApplyStatusResponse = await response.json()
      setLiveStatus(extractLiveStatus(data))
    } catch {
    }
  }, [])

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

  function toggleChannel(channel: Channel, checked: boolean) {
    if (!savedSettings) return
    const next = checked
      ? Array.from(new Set([...savedSettings.channels, channel]))
      : savedSettings.channels.filter(item => item !== channel)
    void patchSettings({ channels: next })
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

  const breaker = liveStatus?.circuit_breaker
  const statusMeta = savedSettings ? autoApplyStatusMeta(savedSettings, breaker) : null

  return (
    <section className="settings-section" id="auto-apply" aria-labelledby="auto-apply-heading">
      <div className="settings-section-head">
        <div className="settings-section-title-group">
          <h2 id="auto-apply-heading">Auto-apply</h2>
          {statusMeta && (
            <span className={`auto-apply-chip auto-apply-chip-${statusMeta.tone}`}>{statusMeta.label}</span>
          )}
        </div>
        <div className="settings-section-actions">
          {savedSettings && (
            <button
              type="button"
              className={savedSettings.enabled ? 'auto-apply-secondary-btn' : 'auto-apply-primary-btn'}
              disabled={saving}
              onClick={() => void patchSettings(
                { enabled: !savedSettings.enabled },
                savedSettings.enabled ? 'Auto-apply paused' : 'Auto-apply enabled',
              )}
            >
              {savedSettings.enabled ? 'Pause' : 'Enable'}
            </button>
          )}
        </div>
      </div>

      {loading ? (
        <div className="auto-apply-loading" aria-busy="true">
          <span className="visually-hidden">Loading auto-apply settings…</span>
          <SkeletonBlock width={280} height={36} radius={8} />
          <SkeletonLine width={340} height={14} />
        </div>
      ) : !savedSettings || !liveStatus ? (
        <p className="settings-error" role="alert">
          {loadError || 'Auto-apply settings are unavailable.'}{' '}
          <button type="button" className="text-button" onClick={() => void load()}>Retry</button>
        </p>
      ) : (
        <>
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

          <AutoApplyConfigPanel
            profile={profile}
            settings={savedSettings}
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
            onRerunDryRun={handleRerunDryRun}
            rerunningDryRun={rerunningDryRun}
            rerunMessage={rerunMessage}
          />
        </>
      )}
    </section>
  )
}
