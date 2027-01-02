import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import SiteHeader from './SiteHeader'
import { getThemePreference, setThemePreference } from './theme'
import type { ThemePreference } from './theme'
import ChatGPTConnection from './ChatGPTConnection'
import type { ProviderId } from './ChatGPTConnection'
import { SkeletonBlock, SkeletonLine } from './Skeleton'
import { AutoApplySettingsSection } from './autoApply/AutoApplyConfigPanel'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

const themeOptions: { value: ThemePreference; label: string }[] = [
  { value: 'system', label: 'System' },
  { value: 'light', label: 'Light' },
  { value: 'dark', label: 'Dark' },
]

const sections = [
  { id: 'ai', label: 'AI & Models' },
  { id: 'auto-apply', label: 'Auto-apply' },
  { id: 'sources', label: 'Discovery sources' },
  { id: 'appearance', label: 'Appearance' },
]

const sourceLinks = [
  { href: '/locations', label: 'Search areas', detail: 'Places and schedules used to discover employers and local roles.' },
  { href: '/feeds', label: 'Job feeds', detail: 'Employer career pages, RSS feeds, and job-search adapters.' },
]

const providerOptions: { value: ProviderId; label: string }[] = [
  { value: 'codex', label: 'ChatGPT' },
  { value: 'claude', label: 'Claude' },
  { value: 'antigravity', label: 'Google Antigravity' },
]

const providerModelOptions: Record<ProviderId, { defaultLabel: string; choices: { value: string; label: string }[] }> = {
  codex: {
    defaultLabel: 'Codex default',
    choices: [
      { value: 'gpt-6.1-sol', label: 'GPT-6.1 Sol' },
      { value: 'gpt-6.1-terra', label: 'GPT-6.1 Terra' },
      { value: 'gpt-6-luna', label: 'GPT-6 Luna' },
    ],
  },
  claude: {
    defaultLabel: 'Claude default',
    choices: [
      { value: 'sonnet', label: 'Claude Sonnet' },
      { value: 'opus', label: 'Claude Opus' },
      { value: 'haiku', label: 'Claude Haiku' },
    ],
  },
  antigravity: {
    defaultLabel: 'Antigravity default',
    choices: [
      { value: 'gemini-4-neon', label: 'Gemini 4 Neon' },
      { value: 'gemini-4-carbon', label: 'Gemini 4 Carbon' },
      { value: 'gemini-4-hydrogen', label: 'Gemini 4 Hydrogen' },
    ],
  },
}

function Chevron() {
  return <svg className="settings-chevron" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">
    <path d="M6 3.5 10.5 8 6 12.5" />
  </svg>
}

function Row({ title, help, children, id }: { title: string; help?: ReactNode; children: ReactNode; id?: string }) {
  return <div className="settings-row">
    <div className="settings-row-label">
      <h3 id={id}>{title}</h3>
      {help && <p>{help}</p>}
    </div>
    <div className="settings-row-control">{children}</div>
  </div>
}

type MatchingStatus = { mode: 'luna' | 'claude' | 'antigravity' | 'local' | 'static'; ready: boolean; reason: string }

function MatchingModel({ refreshKey }: { refreshKey: number }) {
  const [state, setState] = useState<MatchingStatus | null>(null)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    fetch(`${API}/api/v1/matching-model`, { cache: 'no-store', signal: controller.signal })
      .then(response => { if (!response.ok) throw new Error(); return response.json() })
      .then((data: MatchingStatus) => setState(data))
      .catch(() => { if (!controller.signal.aborted) setError('Could not load the matching model.') })
    return () => controller.abort()
  }, [refreshKey])
  async function choose(mode: MatchingStatus['mode']) {
    setSaving(true); setError('')
    try {
      const response = await fetch(`${API}/api/v1/matching-model`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ mode }),
      })
      if (!response.ok) throw new Error()
      setState(await response.json())
    } catch { setError('Could not save the matching model.') }
    finally { setSaving(false) }
  }
  const options: { value: MatchingStatus['mode']; label: string }[] = [
    { value: 'luna', label: 'GPT-6 Luna' },
    { value: 'claude', label: 'Claude' },
    { value: 'antigravity', label: 'Antigravity' },
    { value: 'local', label: 'Local models' },
    { value: 'static', label: 'Static (no AI)' },
  ]
  if (!state && !error) {
    return <div className="settings-model" aria-busy="true">
      <span className="visually-hidden">Loading matching model…</span>
      <SkeletonBlock width={320} height={38} radius={9} />
      <SkeletonLine width={280} height={12} />
    </div>
  }
  const readyLabel = state?.mode === 'luna'
    ? 'Luna scores new postings. Local model containers can stay stopped.'
    : state?.mode === 'claude'
      ? 'Claude scores new postings. Local model containers can stay stopped.'
      : state?.mode === 'antigravity'
        ? 'Google Antigravity scores new postings. Local model containers can stay stopped.'
        : state?.mode === 'static'
          ? 'Postings are scored instantly by text similarity to your CV. No subscription or model server is used; scores are rougher, so check a job before applying.'
          : 'Local containers score new postings, or your laptop GPU while it is online.'
  return <div className="settings-model">
    <div className="settings-segmented" role="radiogroup" aria-labelledby="matching-model-heading">
      {options.map(option => <button type="button" role="radio" key={option.value} disabled={!state || saving}
        aria-checked={state?.mode === option.value} onClick={() => void choose(option.value)}>{option.label}</button>)}
    </div>
    {state && <p className="settings-note" role="status">
      {state.mode === 'local' || state.mode === 'static' ? readyLabel : state.ready ? readyLabel : state.reason}
    </p>}
    {error && <p className="settings-error" role="alert">{error}</p>}
    {state?.mode === 'local' && <LaptopGpu />}
  </div>
}

type LaptopServer = { online: boolean; slots: number } | null
type LaptopGpuStatus = { enabled: boolean; address: string; llm: LaptopServer; reranker: LaptopServer }

function laptopSummary(status: LaptopGpuStatus): string {
  if (!status.address) return 'Not configured'
  const llm = status.llm?.online, reranker = status.reranker?.online
  if (!llm && !reranker) {
    return status.enabled ? 'Offline · homelab containers active' : 'Offline · switched off'
  }
  const parts = [llm ? `analysis ${status.llm?.slots}x` : 'analysis offline',
    reranker ? `CV checks ${status.reranker?.slots}x` : 'CV checks offline']
  return `${status.enabled ? 'Online & active' : 'Online (switched off)'} · ${parts.join(', ')}`
}

function LaptopGpu() {
  const [status, setStatus] = useState<LaptopGpuStatus | null>(null)
  const [address, setAddress] = useState('')
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    let first = true
    const load = () => fetch(`${API}/api/v1/matching-model/laptop-gpu`, { cache: 'no-store', signal: controller.signal })
      .then(response => { if (!response.ok) throw new Error(); return response.json() })
      .then((data: LaptopGpuStatus) => {
        setStatus(data)
        if (first) { setAddress(data.address); first = false }
      })
      .catch(() => { if (!controller.signal.aborted) setError('Could not check the laptop GPU.') })
    void load()
    const timer = window.setInterval(() => { if (document.visibilityState === 'visible') void load() }, 15000)
    return () => { controller.abort(); window.clearInterval(timer) }
  }, [])
  async function save(enabled: boolean, nextAddress: string) {
    setSaving(true); setError('')
    try {
      const response = await fetch(`${API}/api/v1/matching-model/laptop-gpu`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled, address: nextAddress.trim() }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not save the laptop GPU setting.')
      setStatus(data); setAddress(data.address)
    } catch (failure) { setError(failure instanceof Error ? failure.message : 'Could not save the laptop GPU setting.') }
    finally { setSaving(false) }
  }
  const dirty = status !== null && address.trim() !== status.address
  if (!status && !error) {
    return <div className="settings-laptop-skeleton" aria-busy="true">
      <span className="visually-hidden">Checking laptop GPU…</span>
      <SkeletonBlock width={280} height={38} radius={8} />
    </div>
  }
  return <details className="settings-laptop-disclosure">
    <summary>
      <span>Laptop GPU (optional)</span>
      <small>{status ? laptopSummary(status) : 'Unavailable'}</small>
    </summary>
    <div className="settings-laptop">
      <label className="settings-check">
        <input type="checkbox" checked={!!status?.enabled} disabled={!status || saving || !status.address || dirty}
          onChange={event => void save(event.target.checked, status?.address ?? '')} />
        Use my laptop’s GPU while it is online
      </label>
      <form className="settings-inline-form" onSubmit={event => { event.preventDefault(); void save(!!status?.enabled, address) }}>
        <input aria-label="Laptop VPN address" value={address} disabled={!status || saving} maxLength={253}
          placeholder="VPN IP, e.g. 100.64.0.7" spellCheck={false} autoCapitalize="off"
          onChange={event => { setAddress(event.target.value); setError('') }} />
        <button type="submit" disabled={!status || saving || !dirty}>{saving ? 'Saving…' : 'Save'}</button>
      </form>
      {error && <p className="settings-error" role="alert">{error}</p>}
      <a className="settings-action" href={`${API}/api/v1/matching-model/laptop-setup.sh`} download="radius-laptop-gpu.sh">
        Download setup script <Chevron /></a>
      <p className="settings-note">On Fedora with NVIDIA: <code>bash radius-laptop-gpu.sh install</code>, then <code>start</code> or <code>stop</code>. Save the VPN address first.</p>
    </div>
  </details>
}

function ApplicationProvider({
  value,
  loading,
  saving,
  error,
  onSelect,
}: {
  value: ProviderId
  loading: boolean
  saving: boolean
  error: string
  onSelect: (provider: ProviderId) => void
}) {
  if (loading) {
    return <div className="settings-model" aria-busy="true">
      <span className="visually-hidden">Loading AI provider…</span>
      <SkeletonBlock width={310} height={38} radius={9} />
    </div>
  }
  return <div className="settings-model">
    <div className="settings-segmented" role="radiogroup" aria-labelledby="application-provider-heading">
      {providerOptions.map(option => <button type="button" role="radio" key={option.value} disabled={saving}
        aria-checked={value === option.value} onClick={() => onSelect(option.value)}>{option.label}</button>)}
    </div>
    {error && <p className="settings-error" role="alert">{error}</p>}
  </div>
}

function ApplicationModel({ provider, onSaved }: { provider: ProviderId; onSaved: () => void }) {
  const [choice, setChoice] = useState('')
  const [custom, setCustom] = useState('')
  const [savedChoice, setSavedChoice] = useState('')
  const [savedCustom, setSavedCustom] = useState('')
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [message, setMessage] = useState('')
  const [loadError, setLoadError] = useState('')
  const [saveError, setSaveError] = useState('')
  const [retryKey, setRetryKey] = useState(0)

  const config = providerModelOptions[provider]
  const knownIds = config.choices.map(item => item.value)

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setLoadError('')
    setMessage('')
    setSaveError('')
    fetch(`${API}/api/v1/application-preparation?provider=${encodeURIComponent(provider)}`, { cache: 'no-store', signal: controller.signal })
      .then(response => { if (!response.ok) throw new Error(); return response.json() })
      .then(data => {
        const model = typeof data.model === 'string' ? data.model : null
        const nextChoice = model ? (knownIds.includes(model) ? model : 'custom') : ''
        const nextCustom = model && !knownIds.includes(model) ? model : ''
        setChoice(nextChoice)
        setCustom(nextCustom)
        setSavedChoice(nextChoice)
        setSavedCustom(nextCustom)
        setLoading(false)
      }).catch(() => { if (!controller.signal.aborted) { setLoadError('Could not load the model setting.'); setLoading(false) } })
    return () => controller.abort()
  }, [retryKey, provider])

  async function save(next: string, nextCustom = custom) {
    const model = next === 'custom' ? nextCustom.trim() : next
    if (next === 'custom' && !/^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/.test(model)) {
      setSaveError('Enter a valid model ID.'); setMessage(''); return
    }
    setSaving(true); setSaveError(''); setMessage('')
    try {
      const response = await fetch(`${API}/api/v1/application-preparation/model`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model: model || null, provider }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not save the model.')
      setSavedChoice(next)
      setSavedCustom(next === 'custom' ? model : '')
      setMessage('Saved')
      onSaved()
    } catch (reason) {
      setChoice(savedChoice)
      setCustom(savedCustom)
      setSaveError(reason instanceof Error ? reason.message : 'Could not save the model.')
    }
    finally { setSaving(false) }
  }

  if (loading) {
    return <div className="settings-model" aria-busy="true">
      <span className="visually-hidden">Loading application model…</span>
      <SkeletonBlock width={220} height={36} radius={8} />
    </div>
  }

  return <div className="settings-model">
    <select aria-labelledby="application-model-heading" value={choice} disabled={saving || Boolean(loadError)} onChange={event => {
      setChoice(event.target.value); setMessage(''); setSaveError('')
      if (event.target.value !== 'custom') void save(event.target.value)
    }}>
      <option value="">{config.defaultLabel}</option>
      {config.choices.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
      <option value="custom">Other model…</option>
    </select>
    {choice === 'custom' && <form className="settings-inline-form" onSubmit={event => { event.preventDefault(); void save('custom') }}>
      <input aria-label="Model ID" value={custom} disabled={saving} maxLength={100} placeholder="model-id"
        onChange={event => { setCustom(event.target.value); setMessage(''); setSaveError('') }} />
      <button type="submit" disabled={saving || !custom.trim()}>{saving ? 'Saving…' : 'Save'}</button>
    </form>}
    {message && <span className="settings-saved" role="status">{message}</span>}
    {loadError && <p className="settings-error" role="alert">{loadError} <button type="button" className="text-button" onClick={() => setRetryKey(value => value + 1)}>Retry</button></p>}
    {saveError && <p className="settings-error" role="alert">{saveError}</p>}
  </div>
}

export default function SettingsPage() {
  const [theme, setTheme] = useState<ThemePreference>(getThemePreference)
  const [activeProvider, setActiveProvider] = useState<ProviderId>('codex')
  const [providerLoading, setProviderLoading] = useState(true)
  const [providerSaving, setProviderSaving] = useState(false)
  const [providerError, setProviderError] = useState('')
  const [modelRevision, setModelRevision] = useState(0)
  const [connectionRevision, setConnectionRevision] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    fetch(`${API}/api/v1/application-preparation`, { cache: 'no-store', signal: controller.signal })
      .then(response => { if (!response.ok) throw new Error(); return response.json() })
      .then(data => {
        const current = data.active_provider ?? data.provider_id
        if (current === 'codex' || current === 'claude' || current === 'antigravity') {
          setActiveProvider(current)
        }
        setProviderLoading(false)
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setProviderError('Could not load the active AI provider.')
          setProviderLoading(false)
        }
      })
    return () => controller.abort()
  }, [])

  async function chooseProvider(next: ProviderId) {
    if (next === activeProvider) return
    const previous = activeProvider
    setActiveProvider(next)
    setProviderSaving(true)
    setProviderError('')
    try {
      const response = await fetch(`${API}/api/v1/application-preparation/provider`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ provider: next }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not save the AI provider.')
      setModelRevision(value => value + 1)
    } catch (reason) {
      setActiveProvider(previous)
      setProviderError(reason instanceof Error ? reason.message : 'Could not save the AI provider.')
    } finally {
      setProviderSaving(false)
    }
  }

  function chooseTheme(value: ThemePreference) {
    setThemePreference(value)
    setTheme(value)
  }

  const providerLabel = providerOptions.find(item => item.value === activeProvider)?.label ?? 'ChatGPT'

  return <div className="app-shell">
    <SiteHeader active="settings" />
    <main id="main-content" className="content settings-page">
      <header className="settings-head">
        <span className="atelier-eyebrow">Configuration</span>
        <h1>Settings</h1>
        <p>Configure AI models, auto-apply rules, discovery sources, and appearance.</p>
      </header>

      <nav className="settings-nav" aria-label="Settings sections">
        {sections.map(section => <a key={section.id} href={`#${section.id}`}>{section.label}</a>)}
      </nav>

      <section className="settings-section" id="ai" aria-labelledby="ai-heading">
        <span id="matching" className="settings-anchor" />
        <span id="applications" className="settings-anchor" />
        <h2 id="ai-heading">AI &amp; Models</h2>
        <Row id="matching-model-heading" title="Matching model"
          help="GPT-6 Luna, Claude, or Google Antigravity use their connected subscriptions. Local models run on your server or laptop GPU. Static needs neither and is fastest, but least accurate. Switching applies to new work with no automatic fallback.">
          <MatchingModel refreshKey={connectionRevision} />
        </Row>
        <Row id="application-provider-heading" title="Application AI provider"
          help="Chooses which subscription drafts CVs, cover letters, inbox replies, and assisted form fills.">
          <ApplicationProvider
            value={activeProvider}
            loading={providerLoading}
            saving={providerSaving}
            error={providerError}
            onSelect={value => void chooseProvider(value)}
          />
        </Row>
        <Row title={`${providerLabel} connection`} help="Your existing subscription drafts tailored CVs and cover letters. No API key needed.">
          <ChatGPTConnection
            provider={activeProvider}
            refreshKey={modelRevision}
            onChange={() => setConnectionRevision(value => value + 1)}
          />
        </Row>
        <Row id="application-model-heading" title="Application model" help="Used for new preparations and revisions with the selected provider. Availability depends on your subscription.">
          <ApplicationModel provider={activeProvider} onSaved={() => setModelRevision(value => value + 1)} />
        </Row>
        <Row title="Chrome companion" help="Fills profile details, attaches tailored PDFs, and drafts answers for extra form fields directly in your desktop Chrome tab. You always review and submit yourself.">
          <a className="settings-action" href={`${API}/api/v1/companion/download`} download="radius-application-companion.zip">Download extension <Chevron /></a>
          <p className="settings-note">Extract the ZIP and load its <code>extension/</code> folder in <code>chrome://extensions</code> with Developer mode on.</p>
        </Row>
      </section>

      <AutoApplySettingsSection />

      <section className="settings-section" id="sources" aria-labelledby="sources-heading">
        <h2 id="sources-heading">Discovery sources</h2>
        <ul className="settings-link-rows">
          {sourceLinks.map(item => <li key={item.href}><a href={item.href}>
            <span><strong>{item.label}</strong><small>{item.detail}</small></span><Chevron />
          </a></li>)}
        </ul>
      </section>

      <section className="settings-section" id="appearance" aria-labelledby="appearance-heading">
        <h2 id="appearance-heading">Appearance</h2>
        <Row id="theme-heading" title="Color theme" help="Warm paper light mode or deep forest dark mode on this device.">
          <div className="settings-segmented" role="radiogroup" aria-labelledby="theme-heading">
            {themeOptions.map(option => <button type="button" role="radio" key={option.value}
              aria-checked={theme === option.value} onClick={() => chooseTheme(option.value)}>{option.label}</button>)}
          </div>
        </Row>
      </section>
    </main>
  </div>
}
