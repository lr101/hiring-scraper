import { useEffect, useState } from 'react'
import { ApplicationHttpError, applicationRequest, jsonRequest } from './applicationDocuments'
import type { Language, Structure } from './applicationDocuments'
import { DocumentEditor } from './documents/DocumentEditor'
import type { CvDocument } from './documents/types'
import { SkeletonBlock } from './Skeleton'
import { cvFormattingPrompt, cvFormattingPromptDe } from './cv-formatting-prompt.js'
import type { Profile } from './profile'

const API = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

type BaseCvStudioProps = {
  profileId?: number
  cv: Profile['cv']
  photoUrl?: string
  language: Language
  pendingCVs: Partial<Record<Language, File>>
  busy: boolean
  onSwitchLanguage: (language: Language) => void
  onSelectPending: (language: Language, file: File) => void
  onCancelPending: (language: Language) => void
  onCvReplaced: (nextCv: Profile['cv']) => void
  onStructuredSaved: (language: Language) => void
  onRemoveAll: () => void
}

function errorMessage(reason: unknown, fallback: string) {
  return reason instanceof Error ? reason.message : fallback
}

export default function BaseCvStudio({
  profileId,
  cv,
  photoUrl,
  language,
  pendingCVs,
  busy,
  onSwitchLanguage,
  onSelectPending,
  onCancelPending,
  onCvReplaced,
  onStructuredSaved,
  onRemoveAll,
}: BaseCvStudioProps) {
  const [structure, setStructure] = useState<Structure>()
  const [body, setBody] = useState<CvDocument | null>(null)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [uploading, setUploading] = useState(false)
  const [conflict, setConflict] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [reloadTick, setReloadTick] = useState(0)

  const langMeta = cv?.languages?.[language]
  const hasUploadedLang = Boolean(langMeta)
  const structureUrl = profileId ? `${API}/api/v1/profiles/${profileId}/cv/structure?language=${language}` : ''

  useEffect(() => {
    if (!profileId || !hasUploadedLang) {
      setStructure(undefined)
      setBody(null)
      setLoading(false)
      setConflict(false)
      setError('')
      return
    }
    const controller = new AbortController()
    setLoading(true)
    setConflict(false)
    setError('')
    setNotice('')
    void applicationRequest<Structure>(structureUrl, { signal: controller.signal })
      .then(data => {
        if (controller.signal.aborted) return
        setStructure(data)
        setBody(data.document)
      })
      .catch(reason => {
        if (!controller.signal.aborted) setError(errorMessage(reason, 'Could not load the parsed base CV.'))
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    return () => controller.abort()
  }, [profileId, hasUploadedLang, structureUrl, reloadTick, cv?.updated_at])

  const dirty = body !== (structure?.document ?? null)
  const isGerman = language === 'de'
  const langLabel = isGerman ? 'Deutsch' : 'English'
  const text = (en: string, de: string) => isGerman ? de : en

  async function handleFilePick(file: File) {
    if (!/\.tex$/i.test(file.name) || file.size > 5 * 1024 * 1024) {
      setError('Choose a LaTeX .tex CV up to 5 MB.')
      return
    }
    setError('')
    setNotice('')
    if (!profileId) {
      onSelectPending(language, file)
      return
    }
    setUploading(true)
    try {
      const response = await fetch(
        `${API}/api/v1/profiles/${profileId}/cv?filename=${encodeURIComponent(file.name)}&language=${language}`,
        { method: 'PUT', headers: { 'Content-Type': 'application/octet-stream' }, body: file },
      )
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(typeof data?.detail === 'string' ? data.detail : 'Could not attach this CV.')
      }
      onCvReplaced(data)
      setReloadTick(tick => tick + 1)
      setNotice(text(
        `Uploaded ${file.name}. Review the parsed CV below and click “Confirm & enable auto-prep”.`,
        `${file.name} hochgeladen. Prüfe den Lebenslauf unten und klicke auf „Bestätigen & Auto-Vorbereitung aktivieren“.`,
      ))
    } catch (reason) {
      setError(errorMessage(reason, 'Could not attach this CV.'))
    } finally {
      setUploading(false)
    }
  }

  async function saveStructure() {
    if (!profileId || !body || !structure?.revision || saving) return
    setSaving(true)
    setError('')
    setNotice('')
    try {
      const saved = await applicationRequest<Structure>(
        structureUrl,
        jsonRequest('PUT', { document: body, expected_revision: structure.revision }, AbortSignal.timeout(20000)),
      )
      const wasImported = structure.source !== 'stored'
      setStructure(saved)
      setBody(saved.document)
      setConflict(false)
      onStructuredSaved(language)
      setNotice(wasImported
        ? text(
            `${langLabel} base CV confirmed — automatic CV & cover letter drafting is now enabled for ${langLabel} roles.`,
            `Deutscher Basis-Lebenslauf bestätigt — automatische Entwürfe sind jetzt für deutsche Stellen aktiv.`,
          )
        : text(
            `${langLabel} base CV saved. Future application drafts will use your updated version.`,
            `Deutscher Basis-Lebenslauf gespeichert. Künftige Entwürfe verwenden die aktualisierte Version.`,
          ))
    } catch (reason) {
      setConflict(reason instanceof ApplicationHttpError && reason.status === 409)
      setError(errorMessage(reason, 'Could not save base CV changes.'))
    } finally {
      setSaving(false)
    }
  }

  function langReadiness(lang: Language) {
    const entry = cv?.languages?.[lang]
    if (!entry) return { tone: 'empty', label: 'Not uploaded' }
    if (entry.structured || (lang === language && structure?.source === 'stored')) {
      return { tone: 'ready', label: 'Auto-prep active' }
    }
    return { tone: 'needs-confirm', label: 'Needs confirmation' }
  }

  return <section id="profile-cv" className="base-cv-studio" aria-label="Base CV Studio">
    <div className="base-cv-studio-head">
      <div>
        <span className="atelier-eyebrow">{text('Base CV Studio', 'Basis-Lebenslauf-Studio')}</span>
        <h3>{text('Edit & confirm your base CV', 'Basis-Lebenslauf bearbeiten & bestätigen')}</h3>
        <p className="muted">
          {text(
            'Upload, refine, and confirm your English and German base CVs right here. Confirming unlocks background auto-preparation without starting a job application first.',
            'Lade deinen englischen und deutschen Lebenslauf hier hoch, bearbeite ihn direkt und bestätige ihn — damit startet die automatische Bewerbungsvorbereitung sofort.',
          )}
        </p>
      </div>
      <div className="base-cv-lang-cards" role="group" aria-label="Base CV language readiness">
        {(['en', 'de'] as const).map(lang => {
          const state = langReadiness(lang)
          const selected = language === lang
          return <button key={lang} type="button"
            className={`base-cv-lang-card tone-${state.tone} ${selected ? 'is-selected' : ''}`}
            aria-pressed={selected}
            onClick={() => {
              if (dirty && !window.confirm('Discard unsaved edits to this base CV?')) return
              onSwitchLanguage(lang)
            }}>
            <span className="base-cv-lang-name">{lang === 'en' ? 'English' : 'Deutsch'}</span>
            <span className="base-cv-lang-state">
              {state.tone === 'ready' ? '✓ ' : state.tone === 'needs-confirm' ? '● ' : ''}{state.label}
            </span>
          </button>
        })}
      </div>
    </div>

    <div className="base-cv-upload-bar">
      <div className="base-cv-upload-controls">
        <label className="base-cv-file-trigger">
          <span>{uploading ? text('Uploading…', 'Wird hochgeladen…') : hasUploadedLang ? text(`Replace ${langLabel} .tex`, `${langLabel}-.tex ersetzen`) : text(`Upload ${langLabel} .tex CV`, `${langLabel}-.tex hochladen`)}</span>
          <input type="file" accept=".tex" disabled={busy || uploading || saving}
            onChange={event => {
              const file = event.target.files?.[0]
              event.target.value = ''
              if (file) void handleFilePick(file)
            }} />
        </label>
        {hasUploadedLang && profileId && <a className="secondary-small-button"
          href={`${API}/api/v1/profiles/${profileId}/cv?language=${language}`}>
          {text('Download .tex', '.tex herunterladen')}
        </a>}
        <a className="text-button" href={isGerman ? '/cv-templates/cv-de.tex' : '/cv-templates/cv-en.tex'} download>
          {text('Starter template', 'Vorlage laden')}
        </a>
        {cv && <button type="button" className="text-button text-danger" disabled={busy || uploading || saving} onClick={onRemoveAll}>
          {text('Remove all CVs', 'Alle entfernen')}
        </button>}
      </div>
      {langMeta && <span className="base-cv-filename">{langMeta.filename}</span>}
    </div>

    {pendingCVs[language] && <div className="profile-pending-cv">
      <p>{pendingCVs[language]!.name} · {text('will upload when you save your new profile', 'wird beim Speichern hochgeladen')}</p>
      <button type="button" className="text-button" onClick={() => onCancelPending(language)}>Cancel upload</button>
    </div>}

    {cv && !Object.keys(cv.languages ?? {}).length && <p className="muted">
      Replace the previous CV ({cv.filename}) with marked LaTeX sources above.
    </p>}

    {error && <div className="error-banner" role="alert">
      <span>{error}</span>
      {conflict && <button type="button" className="secondary-small-button" onClick={() => setReloadTick(tick => tick + 1)}>
        Reload base CV
      </button>}
    </div>}

    {notice && <div className="base-cv-notice" role="status">{notice}</div>}

    {profileId && hasUploadedLang && (loading ? <div className="skeleton-stack" aria-busy="true">
      <span className="visually-hidden">Loading structured base CV…</span>
      <SkeletonBlock height={56} radius={10} />
      <SkeletonBlock height={280} radius={12} />
    </div> : structure && !body ? <div className="base-cv-parse-errors">
      <strong>{text('Could not parse this LaTeX CV into editable sections', 'Dieser LaTeX-Lebenslauf konnte nicht eingelesen werden')}</strong>
      <ul>{structure.errors.map(item => <li key={item}>{item}</li>)}</ul>
      <p className="muted">{text('Download the starter template or use the formatting prompt below, then re-upload.', 'Nutze die Vorlage oder den Prompt unten und lade die Datei erneut hoch.')}</p>
    </div> : structure && body ? <div className="base-cv-editor-shell">
      <div className={`base-cv-readiness-banner ${structure.source === 'stored' ? 'is-ready' : 'is-pending'}`}>
        <div>
          <strong>
            {structure.source === 'stored'
              ? text(`Auto-preparation enabled for ${langLabel}`, `Auto-Vorbereitung für ${langLabel} aktiv`)
              : text(`Confirm your ${langLabel} base CV to enable auto-preparation`, `Bestätige deinen ${langLabel}-Lebenslauf für die Auto-Vorbereitung`)}
          </strong>
          <p>
            {structure.source === 'stored'
              ? text('Click any section or bullet below to refine it. Saved changes update future tailored drafts.', 'Klicke unten auf beliebige Abschnitte oder Stichpunkte zum Bearbeiten.')
              : text('Review the parsed sections below, improve any wording you like, then confirm once to unlock automatic CV & cover letter drafting.', 'Prüfe die eingelesenen Abschnitte, passe Formulierungen an und bestätige einmalig für automatische Entwürfe.')}
          </p>
        </div>
        <div className="base-cv-readiness-actions">
          <button type="button" className="primary-button"
            disabled={saving || conflict || (!dirty && structure.source === 'stored')}
            onClick={() => void saveStructure()}>
            {saving
              ? text('Saving…', 'Speichert…')
              : structure.source === 'imported'
                ? text('Confirm & enable auto-prep', 'Bestätigen & Auto-Prep aktivieren')
                : dirty
                  ? text('Save base CV changes', 'Änderungen speichern')
                  : text('Confirmed ✓', 'Bestätigt ✓')}
          </button>
          {dirty && <button type="button" className="secondary-small-button" disabled={saving}
            onClick={() => { setBody(structure.document); setError('') }}>
            {text('Revert', 'Zurücksetzen')}
          </button>}
        </div>
      </div>

      <DocumentEditor
        value={body}
        onChange={setBody}
        photoUrl={photoUrl}
        readOnly={saving || uploading}
        saving={saving}
      />
    </div> : null)}

    <details className="base-cv-prompt-disclosure">
      <summary>{text('Prompt for formatting an existing LaTeX CV', 'Prompt zum Formatieren eines bestehenden LaTeX-Lebenslaufs')}</summary>
      <p className="muted">{text('Paste this into ChatGPT with your original CV, verify every fact, then upload the .tex file above.', 'Füge diesen Prompt mit deinem Lebenslauf in ChatGPT ein, prüfe alle Fakten und lade die .tex-Datei oben hoch.')}</p>
      <textarea aria-label="CV formatting prompt" readOnly rows={10} value={isGerman ? cvFormattingPromptDe : cvFormattingPrompt} />
    </details>
  </section>
}
