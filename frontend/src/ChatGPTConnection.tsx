import { useEffect, useState } from 'react'
import { SkeletonLine, SkeletonPill } from './Skeleton'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

export type ProviderId = 'codex' | 'claude' | 'antigravity'

export type ProviderConnection = {
  enabled: boolean
  available: boolean
  provider?: string
  provider_id?: ProviderId
  active_provider?: ProviderId
  label?: string
  login_state: string
  login_flow?: 'device_code' | 'code_paste'
  login_error?: string
  user_code?: string
  verification_url?: string
  usage_url?: string
  model?: string | null
  metered?: boolean
  providers?: Record<ProviderId, ProviderConnection>
}

export default function ChatGPTConnection({
  onChange,
  preparing = false,
  compact = false,
  refreshKey = 0,
  provider,
}: {
  onChange?: (enabled: boolean) => void
  preparing?: boolean
  compact?: boolean
  refreshKey?: number
  provider?: ProviderId
}) {
  const [connection, setConnection] = useState<ProviderConnection | null>(null)
  const [revision, setRevision] = useState(0)
  const [busy, setBusy] = useState(false)
  const [code, setCode] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const query = provider ? `?provider=${encodeURIComponent(provider)}` : ''
    async function refresh() {
      try {
        const response = await fetch(`${API}/api/v1/application-preparation${query}`, { signal: controller.signal, cache: 'no-store' })
        if (!response.ok) throw new Error('Could not check your AI connection.')
        const data: ProviderConnection = await response.json()
        if (controller.signal.aborted) return
        setConnection(data)
        onChange?.(data.enabled === true)
        if (!compact && ['starting', 'pending'].includes(data.login_state)) {
          timer = setTimeout(() => void refresh(), 1000)
        }
      } catch {
        if (!controller.signal.aborted) {
          setError('Could not check your AI connection. Reload to try again.')
          onChange?.(false)
        }
      }
    }
    void refresh()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [revision, onChange, refreshKey, compact, provider])

  const label = connection?.label || (provider === 'claude' ? 'Claude' : provider === 'antigravity' ? 'Google Antigravity' : 'ChatGPT')
  const providerId = provider ?? connection?.provider_id
  const usageUrl = connection?.usage_url || 'https://chatgpt.com/settings/usage'
  const loginFlow = connection?.login_flow || 'device_code'

  async function change(action: 'login' | 'logout') {
    setBusy(true); setError('')
    try {
      const payload = providerId ? { provider: providerId } : {}
      const response = await fetch(`${API}/api/v1/application-preparation/${action}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      })
      const data = await response.json()
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Could not update your ${label} connection.`)
      setConnection(data)
      onChange?.(data.enabled === true)
      setCode('')
      setRevision(value => value + 1)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : `Could not update your ${label} connection.`)
    } finally {
      setBusy(false)
    }
  }

  async function submitCode() {
    const trimmed = code.trim()
    if (!trimmed) return
    setBusy(true); setError('')
    try {
      const payload = providerId ? { code: trimmed, provider: providerId } : { code: trimmed }
      const response = await fetch(`${API}/api/v1/application-preparation/login/code`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      })
      const data = await response.json()
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `Could not complete ${label} sign-in.`)
      setConnection(data)
      onChange?.(data.enabled === true)
      if (data.enabled) setCode('')
      setRevision(value => value + 1)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : `Could not complete ${label} sign-in.`)
    } finally {
      setBusy(false)
    }
  }

  const pending = ['starting', 'pending'].includes(connection?.login_state ?? '')
  return <div className={`chatgpt-connection${compact ? ' is-compact' : ''}`} role="group" aria-label={`${label} subscription connection`}>
    {!connection && !error ? <div className="connection-skeleton" aria-busy="true">
      <span className="visually-hidden">Checking your {label} connection…</span>
      {compact ? <SkeletonPill width={138} height={24} /> : <>
        <SkeletonLine width={190} height={15} />
        <SkeletonLine width={240} height={32} />
      </>}
    </div>
      : connection?.enabled ? <>
        <p className="finish-help connection-ready"><span className="connection-dot" aria-hidden="true" />{label} connected</p>
        {!compact && <div className="finish-actions">
          <a href={usageUrl} target="_blank" rel="noreferrer">Manage {label} usage ↗</a>
          <button type="button" className="finish-text-button text-danger" disabled={busy || preparing}
            onClick={() => { if (window.confirm(`Disconnect ${label}? You can reconnect anytime in Settings.`)) void change('logout') }}>
            Disconnect {label}
          </button>
        </div>}
      </>
      : compact ? <div className="connection-compact-disconnected">
        <p className="finish-help">
          {connection && !connection.available
            ? `The ${label} runtime is unavailable in this environment.`
            : `${label} is not connected yet.`}
        </p>
        {(!connection || connection.available) && <a className="settings-inline-link" href="/settings#applications">Connect in Settings →</a>}
      </div>
      : pending && connection ? <>
        {loginFlow === 'device_code' ? (
          connection.user_code && connection.verification_url === 'https://auth.openai.com/codex/device' ? <>
            <p>Open ChatGPT and enter this one-time code:</p>
            <p><code aria-label="ChatGPT sign-in code">{connection.user_code}</code></p>
            <a className="primary-button" href={connection.verification_url} target="_blank" rel="noreferrer">Open ChatGPT sign-in</a>
            <p className="finish-help connection-check" role="status"><span className="finish-spinner" aria-hidden="true" />Waiting for your approval in ChatGPT. This sign-in expires after 15 minutes.</p>
          </> : <p className="finish-help connection-check" role="status"><span className="finish-spinner" aria-hidden="true" />Starting ChatGPT sign-in…</p>
        ) : (
          connection.verification_url ? <>
            <p>Sign in with {label} in your browser, then paste the authorization code here:</p>
            <p><a className="primary-button" href={connection.verification_url} target="_blank" rel="noreferrer">Open {label} sign-in</a></p>
            <form className="settings-inline-form" onSubmit={event => { event.preventDefault(); void submitCode() }}>
              <input
                aria-label={`${label} authorization code`}
                value={code}
                disabled={busy}
                maxLength={2048}
                placeholder={providerId === 'antigravity' ? 'Authorization code or callback URL' : 'Authorization code'}
                spellCheck={false}
                autoCapitalize="off"
                onChange={event => { setCode(event.target.value); setError('') }}
              />
              <button type="submit" disabled={busy || !code.trim()}>{busy ? 'Signing in…' : 'Complete sign-in'}</button>
            </form>
            <p className="finish-help connection-check" role="status"><span className="finish-spinner" aria-hidden="true" />Waiting for the authorization code. This sign-in expires after 15 minutes.</p>
          </> : <p className="finish-help connection-check" role="status"><span className="finish-spinner" aria-hidden="true" />Starting {label} sign-in…</p>
        )}
      </>
      : connection ? <>
        <button disabled={busy || !connection.available} onClick={() => void change('login')}>
          {busy && <span className="finish-spinner" aria-hidden="true" />}{busy ? 'Starting sign-in…' : `Continue with ${label}`}
        </button>
        <p className="finish-help">
          {connection.available
            ? `Connect your ${label} subscription once to prepare documents here. No API key is needed.`
            : `The ${label} runtime is missing. Use the current Radius release image or install its pinned runtime.`}
        </p>
        {connection.login_state === 'expired' && <p className="finish-help">The sign-in expired. Continue with {label} to start a fresh sign-in.</p>}
      </> : null}
    {(error || connection?.login_error) && <p className="preparation-error" role="alert">{error || connection?.login_error}</p>}
  </div>
}
