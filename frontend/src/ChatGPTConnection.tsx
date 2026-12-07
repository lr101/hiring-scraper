import { useEffect, useState } from 'react'
import { SkeletonLine, SkeletonPill } from './Skeleton'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')
type Connection = {
  enabled: boolean; available: boolean; login_state: string; login_error?: string
  user_code?: string; verification_url?: string; model?: string | null
}

export default function ChatGPTConnection({ onChange, preparing = false, compact = false, refreshKey = 0 }: {
  onChange?: (enabled: boolean) => void; preparing?: boolean; compact?: boolean; refreshKey?: number
}) {
  const [connection, setConnection] = useState<Connection | null>(null)
  const [revision, setRevision] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    async function refresh() {
      try {
        const response = await fetch(`${API}/api/v1/application-preparation`, { signal: controller.signal, cache: 'no-store' })
        if (!response.ok) throw new Error('Could not check your ChatGPT connection.')
        const data: Connection = await response.json()
        if (controller.signal.aborted) return
        setConnection(data); onChange?.(data.enabled === true)
        if (!compact && ['starting', 'pending'].includes(data.login_state)) {
          timer = setTimeout(() => void refresh(), 1000)
        }
      } catch {
        if (!controller.signal.aborted) { setError('Could not check your ChatGPT connection. Reload to try again.'); onChange?.(false) }
      }
    }
    void refresh()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [revision, onChange, refreshKey, compact])

  async function change(action: 'login' | 'logout') {
    setBusy(true); setError('')
    try {
      const response = await fetch(`${API}/api/v1/application-preparation/${action}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      })
      const data = await response.json()
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not update your ChatGPT connection.')
      setConnection(data); onChange?.(data.enabled === true); setRevision(value => value + 1)
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not update your ChatGPT connection.') }
    finally { setBusy(false) }
  }

  const pending = ['starting', 'pending'].includes(connection?.login_state ?? '')
  return <div className={`chatgpt-connection${compact ? ' is-compact' : ''}`} role="group" aria-label="ChatGPT subscription connection">
    {!connection && !error ? <div className="connection-skeleton" aria-busy="true">
      <span className="visually-hidden">Checking your ChatGPT connection…</span>
      {compact ? <SkeletonPill width={138} height={24} /> : <>
        <SkeletonLine width={190} height={15} />
        <SkeletonLine width={240} height={32} />
      </>}
    </div>
      : connection?.enabled ? <>
        <p className="finish-help connection-ready"><span className="connection-dot" aria-hidden="true" />ChatGPT connected</p>
        {!compact && <div className="finish-actions">
          <a href="https://chatgpt.com/settings/usage" target="_blank" rel="noreferrer">Manage ChatGPT usage ↗</a>
          <button type="button" className="finish-text-button text-danger" disabled={busy || preparing}
            onClick={() => { if (window.confirm('Disconnect ChatGPT? You can reconnect anytime in Settings.')) void change('logout') }}>Disconnect ChatGPT</button>
        </div>}
      </>
      : compact ? <div className="connection-compact-disconnected">
        <p className="finish-help">
          {connection && !connection.available
            ? 'The subscription runtime is unavailable in this environment.'
            : 'ChatGPT is not connected yet.'}
        </p>
        {(!connection || connection.available) && <a className="settings-inline-link" href="/settings#applications">Connect in Settings →</a>}
      </div>
      : pending && connection ? <>
        {connection.user_code && connection.verification_url === 'https://auth.openai.com/codex/device' ? <>
          <p>Open ChatGPT and enter this one-time code:</p>
          <p><code aria-label="ChatGPT sign-in code">{connection.user_code}</code></p>
          <a className="primary-button" href={connection.verification_url} target="_blank" rel="noreferrer">Open ChatGPT sign-in</a>
          <p className="finish-help connection-check" role="status"><span className="finish-spinner" aria-hidden="true" />Waiting for your approval in ChatGPT. This sign-in expires after 15 minutes.</p>
        </> : <p className="finish-help connection-check" role="status"><span className="finish-spinner" aria-hidden="true" />Starting ChatGPT sign-in…</p>}
      </>
      : connection ? <>
        <button disabled={busy || !connection.available} onClick={() => void change('login')}>
          {busy && <span className="finish-spinner" aria-hidden="true" />}{busy ? 'Starting sign-in…' : 'Continue with ChatGPT'}
        </button>
        <p className="finish-help">{connection.available ? 'Connect your ChatGPT subscription once to prepare documents here. No API key is needed.' : 'The subscription runtime is missing. Use the current Radius release image or install its pinned Codex runtime.'}</p>
        {connection.login_state === 'expired' && <p className="finish-help">The sign-in expired. Continue with ChatGPT to get a new code.</p>}
      </> : null}
    {(error || connection?.login_error) && <p className="preparation-error" role="alert">{error || connection?.login_error}</p>}
  </div>
}
