export type HandoffField = {
  key: string
  label: string
  value: string
}

export type WorkspaceTabId = 'cv' | 'letter' | 'apply' | 'email' | 'setup'

export type PreparationNextAction = {
  kind: 'generate' | 'review_base' | 'email' | 'form' | 'mark_applied'
  label: string
  summary: string
  targetTab?: 'setup' | 'email' | 'apply'
  disabled?: boolean
}

export type AuditAttachmentItem = {
  key: string
  filename: string
}

export type AuditFilledField = {
  label: string
  value: string
}

const CAPTCHA_RE =
  /captcha|recaptcha|hcaptcha|turnstile|altcha|not\s+a\s+robot|kein\s+roboter|verify\s+you\s+are\s+human|are\s+you\s+human|human\s+verification|mensch.*bestätig|bot\s+check|anti.?bot|cloudflare|security\s+challenge|security\s+check/i

const EMAIL_RE = /[A-Z0-9._%+-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)+/gi

const EMAIL_FORBIDDEN_RE =
  /\b(?:keine\s+(?:bewerbung(?:en|sunterlagen)?|unterlagen|e-?mail-?bewerbung(?:en)?)\s*(?:per|via|über|ueber)?\s*e-?mail|bewerbung(?:en|sunterlagen)?\s+per\s+e-?mail[^.;!\n]{0,60}\b(?:nicht|ausgeschlossen|unzulässig|abgelehnt)|(?:do\s+not|don'?t|never|please\s+do\s+not)\s+(?:send|e-?mail|submit)[^.;!\n]{0,60}\b(?:application|cv|resume|by\s+e-?mail|via\s+e-?mail)|(?:no|not)\s+(?:applications?|cvs?|resumes?)\s+(?:accepted\s+)?(?:by|via)\s+e-?mail|applications?\s+(?:sent|submitted)\s+(?:by|via)\s+e-?mail[^.;!\n]{0,60}\b(?:not\s+(?:accepted|considered|processed)|will\s+not))\b/i

const NON_APPLICATION_LOCAL_RE =
  /^(?:no-?reply|do-?not-?reply|noreply|datenschutz|privacy|dsgvo|gdpr|impressum|legal|abuse|postmaster|webmaster|mailer-daemon)$/i

const CLAUSE_NEGATION_RE =
  /\b(?:nicht|keine[rn]?|bitte\s+nicht|not|no|never|do\s+not|don'?t)\b[^.;!\n]{0,40}\b(?:e-?mail|mail|bewerb\w*|send|apply|submit)\b/i

export function hasCaptchaBlocker(parts: Array<string | null | undefined>): boolean {
  return parts.some(part => Boolean(part && CAPTCHA_RE.test(part)))
}

export function shouldDefaultHandoffOpen(isNarrowViewport: boolean, hasLiveSession: boolean): boolean {
  return isNarrowViewport && !hasLiveSession
}

export function buildEmailSendPayload(input: {
  to: string
  subject: string
  body: string
  defaultDocuments: string[]
  optionalDocuments: string[]
  overrides: Record<string, boolean>
}): { to: string; subject: string; body: string; attachments: string[] } {
  const { selected } = resolveEmailAttachments(
    input.defaultDocuments,
    input.optionalDocuments,
    input.overrides,
  )
  return {
    to: input.to.trim(),
    subject: input.subject.trim(),
    body: input.body.trim(),
    attachments: selected,
  }
}

export function hasReadyDocuments(documents?: { state?: string } | null): boolean {
  return documents?.state === 'ready'
}

function isValidEmployerEmail(raw: unknown): boolean {
  if (typeof raw !== 'string') return false
  const trimmed = raw.trim()
  if (!trimmed || /\s/.test(trimmed)) return false
  const at = trimmed.indexOf('@')
  if (at <= 0 || at !== trimmed.lastIndexOf('@')) return false
  const local = trimmed.slice(0, at)
  const domain = trimmed.slice(at + 1)
  if (!domain.includes('.') || domain.startsWith('.') || domain.endsWith('.')) return false
  return !NON_APPLICATION_LOCAL_RE.test(local)
}

export function hasEmployerContactEmail(input: {
  autoApplicationChannel?: 'email' | 'form' | null
  contactEmail?: string | null
  rawMetadata?: Record<string, unknown> | null
  description?: string | null
}): boolean {
  if (input.autoApplicationChannel === 'email') return true
  if (isValidEmployerEmail(input.contactEmail)) return true
  const description = input.description ?? ''
  if (description && EMAIL_FORBIDDEN_RE.test(description)) return false
  const metaEmail = input.rawMetadata?.application_email ?? input.rawMetadata?.contact_email
  if (isValidEmployerEmail(metaEmail)) return true
  if (!description) return false
  const normalized = description
    .replace(/<[^>]*>/g, ' ')
    .replace(/(?<=[A-Z0-9._%+-])\s*[(\[]\s*(?:at|ät|aet)\s*[)\]]\s*(?=[A-Z0-9-])/gi, '@')
    .replace(/(?<=[A-Z0-9-])\s*[(\[]\s*(?:dot|punkt)\s*[)\]]\s*(?=[A-Z0-9-])/gi, '.')
  for (const match of normalized.matchAll(EMAIL_RE)) {
    const candidate = match[0]
    if (!isValidEmployerEmail(candidate)) continue
    const start = match.index ?? 0
    const clauseStart = Math.max(0, start - 90)
    const clauseEnd = Math.min(normalized.length, start + candidate.length + 90)
    const clause = normalized.slice(clauseStart, clauseEnd)
    if (CLAUSE_NEGATION_RE.test(clause)) continue
    return true
  }
  return false
}

export function recommendedSubmissionTab(input: {
  documents?: { state?: string } | null
  autoApplicationChannel?: 'email' | 'form' | null
  contactEmail?: string | null
  rawMetadata?: Record<string, unknown> | null
  description?: string | null
  hasPostingUrl?: boolean
}): 'email' | 'apply' | null {
  if (!hasReadyDocuments(input.documents)) return null
  if (hasEmployerContactEmail(input) || input.hasPostingUrl === false) return 'email'
  return 'apply'
}

export function withApplyTab(href: string, tab?: WorkspaceTabId | null): string {
  if (!tab) return href
  const url = new URL(href, 'http://localhost')
  url.searchParams.set('tab', tab)
  return `${url.pathname}${url.search}${url.hash}`
}

export function resolveFinishStage<T extends string>(
  stage: T | null | undefined,
  emailSent: boolean,
  notYetApplied: ReadonlySet<string>,
): T | 'waiting_for_reply' | null | undefined {
  if (emailSent && (!stage || notYetApplied.has(stage))) {
    return 'waiting_for_reply'
  }
  return stage
}

export function resolvePreparationNextAction(input: {
  closed: boolean
  applied: boolean
  documentsLoaded: boolean
  hasDocuments: boolean
  preparing: boolean
  canPrepare: boolean
  baseNeedsReview: boolean
  emailReady: boolean
  recipient?: string
  hasPostingUrl: boolean
  handedOff: boolean
  activeTab: WorkspaceTabId
}): PreparationNextAction | null {
  if (input.applied || input.closed || !input.documentsLoaded || input.preparing) return null

  if (!input.hasDocuments) {
    if (input.activeTab === 'setup') return null
    if (input.baseNeedsReview) {
      return {
        kind: 'review_base',
        label: 'Review base CV',
        summary: 'Confirm your base CV in Setup to generate tailored documents.',
        targetTab: 'setup',
      }
    }
    return {
      kind: 'generate',
      label: 'Generate documents',
      summary: 'Create a tailored CV and cover letter for this role.',
      targetTab: input.canPrepare ? undefined : 'setup',
    }
  }

  if (input.handedOff) {
    return {
      kind: 'mark_applied',
      label: 'Mark as applied',
      summary: 'Submitted your application? Track it in Journey.',
    }
  }

  if (input.emailReady || !input.hasPostingUrl) {
    if (input.activeTab === 'email') return null
    const target = input.recipient?.trim()
    return {
      kind: 'email',
      label: 'Review & send email',
      summary: target ? `Ready to send to ${target}.` : 'Your documents are ready to send by email.',
      targetTab: 'email',
    }
  }

  if (input.activeTab === 'apply') return null
  return {
    kind: 'form',
    label: 'Fill / open form',
    summary: 'Your documents are ready for the employer’s application form.',
    targetTab: 'apply',
  }
}

export function extractEmailAttachments(detail: {
  attachments?: Array<{ key?: string; filename?: string } | string> | Record<string, string> | null
  email?: { attachments?: Record<string, string> | string[] | null } | null
  email_snapshot?: { attachments?: Record<string, string> | string[] | null } | null
}): AuditAttachmentItem[] {
  const raw = detail.email_snapshot?.attachments ?? detail.attachments ?? detail.email?.attachments
  if (!raw) return []
  const items: AuditAttachmentItem[] = []
  const seen = new Set<string>()
  if (Array.isArray(raw)) {
    raw.forEach((entry, index) => {
      if (typeof entry === 'string') {
        const filename = entry.trim()
        if (!filename || seen.has(filename.toLowerCase())) return
        seen.add(filename.toLowerCase())
        items.push({ key: `attachment_${index}`, filename })
        return
      }
      if (entry && typeof entry === 'object') {
        const filename = typeof entry.filename === 'string' ? entry.filename.trim() : ''
        const key = typeof entry.key === 'string' && entry.key.trim() ? entry.key.trim() : `attachment_${index}`
        if (!filename || seen.has(filename.toLowerCase())) return
        seen.add(filename.toLowerCase())
        items.push({ key, filename })
      }
    })
    return items
  }
  if (typeof raw === 'object') {
    for (const [key, value] of Object.entries(raw)) {
      const filename = typeof value === 'string' ? value.trim() : ''
      if (!filename || seen.has(filename.toLowerCase())) continue
      seen.add(filename.toLowerCase())
      items.push({ key, filename })
    }
  }
  return items
}

export function extractFilledFields(detail: {
  filled_fields?: unknown
  form_audit?: { filled_fields?: unknown } | null
}): AuditFilledField[] {
  const sources = [detail.form_audit?.filled_fields, detail.filled_fields]
  const items: AuditFilledField[] = []
  const seen = new Set<string>()
  for (const raw of sources) {
    if (!raw) continue
    if (Array.isArray(raw)) {
      for (const entry of raw) {
        if (!entry || typeof entry !== 'object') continue
        const record = entry as Record<string, unknown>
        const rawLabel = record.label ?? record.field ?? record.name ?? record.key
        const rawValue = record.value ?? record.answer ?? record.text
        const label = typeof rawLabel === 'string' ? rawLabel.trim() : ''
        const value = typeof rawValue === 'string' || typeof rawValue === 'number' || typeof rawValue === 'boolean'
          ? String(rawValue).trim()
          : ''
        if (!label || !value) continue
        const dedupeKey = `${label.toLowerCase()}|${value.toLowerCase()}`
        if (seen.has(dedupeKey)) continue
        seen.add(dedupeKey)
        items.push({ label, value })
      }
    } else if (typeof raw === 'object') {
      for (const [rawLabel, rawValue] of Object.entries(raw as Record<string, unknown>)) {
        const label = rawLabel.trim()
        const value = typeof rawValue === 'string' || typeof rawValue === 'number' || typeof rawValue === 'boolean'
          ? String(rawValue).trim()
          : ''
        if (!label || !value) continue
        const dedupeKey = `${label.toLowerCase()}|${value.toLowerCase()}`
        if (seen.has(dedupeKey)) continue
        seen.add(dedupeKey)
        items.push({ label, value })
      }
    }
  }
  return items
}

export function extractUploadedDocuments(detail: {
  uploaded_documents?: unknown
  form_audit?: { uploaded_documents?: unknown } | null
}): string[] {
  const sources = [detail.form_audit?.uploaded_documents, detail.uploaded_documents]
  const items: string[] = []
  const seen = new Set<string>()
  for (const raw of sources) {
    if (!Array.isArray(raw)) continue
    for (const entry of raw) {
      const value = typeof entry === 'string' ? entry.trim() : ''
      if (!value || seen.has(value.toLowerCase())) continue
      seen.add(value.toLowerCase())
      items.push(value)
    }
  }
  return items
}

export function extractCompletenessWarnings(detail: {
  completeness_warnings?: unknown
  missing_asks?: unknown
  skipped_attachments?: unknown
  form_audit?: { completeness_warnings?: unknown; missing_asks?: unknown } | null
  email?: { completeness_warnings?: unknown; missing_asks?: unknown } | null
}): string[] {
  const sources = [
    detail.completeness_warnings,
    detail.missing_asks,
    detail.form_audit?.completeness_warnings,
    detail.form_audit?.missing_asks,
    detail.email?.completeness_warnings,
    detail.email?.missing_asks,
  ]
  const items: string[] = []
  const seen = new Set<string>()
  for (const raw of sources) {
    if (!Array.isArray(raw)) continue
    for (const entry of raw) {
      let text = ''
      if (typeof entry === 'string') {
        text = entry.trim()
      } else if (entry && typeof entry === 'object') {
        const record = entry as Record<string, unknown>
        const primary = record.message ?? record.detail ?? record.reason ?? record.ask ?? record.label
        text = typeof primary === 'string' ? primary.trim() : ''
      }
      if (!text || seen.has(text.toLowerCase())) continue
      seen.add(text.toLowerCase())
      items.push(text)
    }
  }
  if (Array.isArray(detail.skipped_attachments)) {
    for (const entry of detail.skipped_attachments) {
      const filename = typeof entry === 'string' ? entry.trim() : ''
      if (!filename) continue
      const text = `Attachment exceeds email size limit: ${filename}`
      if (seen.has(text.toLowerCase())) continue
      seen.add(text.toLowerCase())
      items.push(text)
    }
  }
  return items
}

export function extractAddressedTo(detail: {
  email?: { contact_name?: string | null; salutation?: string | null } | null
  email_snapshot?: { contact_name?: string | null; salutation?: string | null } | null
}): string | null {
  const name = (detail.email_snapshot?.contact_name ?? detail.email?.contact_name ?? '').trim()
  if (name) return name
  const salutation = (detail.email_snapshot?.salutation ?? detail.email?.salutation ?? '').trim()
  return salutation || null
}

export function safeExternalUrl(url: string | null | undefined): string | null {
  const trimmed = (url ?? '').trim()
  if (!trimmed) return null
  try {
    const parsed = new URL(trimmed)
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : null
  } catch {
    return null
  }
}

export function handoffDocumentTitle(key: string, labels?: Record<string, string>): string {
  if (key === 'cv') return 'CV'
  if (key === 'cover_letter') return 'Cover letter'
  const raw = (labels?.[key] ?? '').trim()
  if (!raw) return key
  const colon = raw.indexOf(':')
  const withoutCategory = colon >= 0 ? raw.slice(colon + 1).trim() : raw
  const cleaned = withoutCategory.replace(/\s*\([^()]*\.pdf\)\s*$/i, '').trim()
  return cleaned || raw
}

export function isLongAnswer(value: string): boolean {
  return value.includes('\n') || value.trim().length > 72
}

export function remainingProfileFields(
  profileFields: HandoffField[],
  filledFields: HandoffField[],
): HandoffField[] {
  if (!filledFields.length) return profileFields
  const filledValues = new Set(
    filledFields
      .map(item => item.value.replace(/\s+/g, ' ').trim().toLowerCase())
      .filter(Boolean),
  )
  return profileFields.filter(item => {
    const normalized = item.value.replace(/\s+/g, ' ').trim().toLowerCase()
    return Boolean(normalized) && !filledValues.has(normalized)
  })
}

export function resolveEmailAttachments(
  defaultDocuments: string[],
  optionalDocuments: string[],
  overrides: Record<string, boolean>,
): { allDocuments: string[]; selected: string[]; customized: boolean } {
  const defaultSet = new Set(defaultDocuments)
  const allDocuments = [
    ...defaultDocuments,
    ...optionalDocuments.filter(key => !defaultSet.has(key)),
  ]
  const selected = allDocuments.filter(key => {
    if (Object.prototype.hasOwnProperty.call(overrides, key)) {
      return Boolean(overrides[key])
    }
    return defaultSet.has(key)
  })
  const customized = allDocuments.some(key => (
    Object.prototype.hasOwnProperty.call(overrides, key) && Boolean(overrides[key]) !== defaultSet.has(key)
  ))
  return { allDocuments, selected, customized }
}

const GENERIC_GREETING_LINE_RE =
  /^(?:Liebes(?:\s+[^\n,]{1,60})?Team\s*,|Liebes\s+Team\s+von\s+[^\n,]{1,60},|Sehr\s+geehrte\s+Damen\s+und\s+Herren\s*,|Dear(?:\s+[^\n,]{1,60})?\s+Hiring\s+Team\s*,|Dear\s+Hiring\s+Manager\s*,)$/i

export function applyDiscoveredSalutation(body: string, salutation: string | null | undefined): string {
  const cleanSalutation = (salutation ?? '').trim()
  if (!cleanSalutation || !body.trim()) return body
  const firstBreak = body.indexOf('\n')
  if (firstBreak < 0) return body
  const firstLine = body.slice(0, firstBreak).trim()
  if (!GENERIC_GREETING_LINE_RE.test(firstLine)) return body
  return `${cleanSalutation}${body.slice(firstBreak)}`
}

export async function copyTextToClipboard(text: string): Promise<boolean> {
  const value = text.trim()
  if (!value) return false
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(value)
      return true
    } catch {
      // Fall back to execCommand below for mobile/non-HTTPS contexts.
    }
  }
  if (typeof document === 'undefined' || !document.body) return false
  const area = document.createElement('textarea')
  area.value = value
  area.setAttribute('readonly', '')
  area.style.position = 'fixed'
  area.style.top = '-9999px'
  area.style.opacity = '0'
  document.body.appendChild(area)
  area.focus()
  area.select()
  try {
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    document.body.removeChild(area)
  }
}
