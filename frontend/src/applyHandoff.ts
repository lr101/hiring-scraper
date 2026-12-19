export type HandoffField = {
  key: string
  label: string
  value: string
}

const CAPTCHA_RE =
  /captcha|recaptcha|hcaptcha|turnstile|altcha|not\s+a\s+robot|kein\s+roboter|verify\s+you\s+are\s+human|are\s+you\s+human|human\s+verification|mensch.*bestätig|bot\s+check|anti.?bot|cloudflare|security\s+challenge|security\s+check/i

export function hasCaptchaBlocker(parts: Array<string | null | undefined>): boolean {
  return parts.some(part => Boolean(part && CAPTCHA_RE.test(part)))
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
