import { CV_FORMAT } from './types.ts'
import type { ApplicationDocument, CvDocument, Entry, LetterDocument, Section, Unit } from './types.ts'

function unitFullText(unit: Unit): string {
  const lead = unit.lead_in.trim()
  const body = unit.text.trim()
  if (lead && body) return `${lead} ${body}`
  return lead || body
}

function formatDateRange(entry: Entry, language: CvDocument['language']): string {
  const { start, end, current } = entry.locked
  const trimmedStart = start.trim()
  const trimmedEnd = (end ?? '').trim()
  if (current) {
    const present = language === 'de' ? 'heute' : 'present'
    return trimmedStart ? `${trimmedStart}–${present}` : present
  }
  if (!trimmedEnd || trimmedEnd === trimmedStart) return trimmedStart
  return trimmedStart ? `${trimmedStart}–${trimmedEnd}` : trimmedEnd
}

function formatEntryLines(entry: Entry, language: CvDocument['language']): string[] {
  const lines: string[] = []
  const label = entry.label.trim()
  if (label) lines.push(label)

  const company = entry.locked.company.trim()
  const location = entry.locked.location.trim()
  const companyLine = company && location ? `${company} — ${location}` : company || location
  if (companyLine) lines.push(companyLine)

  const title = entry.locked.title.trim()
  const dates = formatDateRange(entry, language)
  if (title && dates) lines.push(`${title} (${dates})`)
  else if (title || dates) lines.push(title || dates)

  for (const unit of entry.intro) {
    if (unit.hidden) continue
    const rendered = unitFullText(unit)
    if (rendered) lines.push(rendered)
  }
  for (const unit of entry.units) {
    if (unit.hidden) continue
    const rendered = unitFullText(unit)
    if (rendered) lines.push(`- ${rendered}`)
  }
  return lines
}

function formatSectionBlock(section: Section, language: CvDocument['language']): string {
  const parts: string[] = []
  const visibleUnits = section.units
    .filter((unit) => !unit.hidden)
    .map((unit) => unitFullText(unit))
    .filter(Boolean)

  if (visibleUnits.length > 0) {
    if (section.layout === 'inline') {
      parts.push(visibleUnits.join(' • '))
    } else if (section.layout === 'bullets') {
      parts.push(visibleUnits.map((item) => `- ${item}`).join('\n'))
    } else {
      parts.push(visibleUnits.join('\n'))
    }
  }

  if (section.entries.length > 0) {
    const entryBlocks = section.entries
      .map((entry) => formatEntryLines(entry, language).join('\n'))
      .filter(Boolean)
    if (entryBlocks.length > 0) parts.push(entryBlocks.join('\n\n'))
  }

  if (parts.length === 0) return ''
  const body = parts.join('\n\n')
  const title = section.title.trim()
  return title ? `${title}\n${body}` : body
}

/**
 * Plain-text CV content suitable for pasting into forms or notes, skipping hidden units.
 */
export function extractCvCopyText(doc: CvDocument): string {
  const blocks: string[] = []
  const headerLines: string[] = []
  if (doc.header.name.trim()) headerLines.push(doc.header.name.trim())
  if (!doc.headline.hidden) {
    const headlineText = unitFullText(doc.headline)
    if (headlineText) headerLines.push(headlineText)
  }
  const contacts = doc.header.contacts.map((contact) => contact.text.trim()).filter(Boolean)
  if (contacts.length > 0) headerLines.push(contacts.join(' | '))
  if (headerLines.length > 0) blocks.push(headerLines.join('\n'))

  let previousGroup = ''
  for (const section of doc.sections) {
    const block = formatSectionBlock(section, doc.language)
    if (!block) continue
    const group = (section.group ?? '').trim()
    blocks.push(group && group !== previousGroup ? `${group}\n${block}` : block)
    previousGroup = group
  }
  return blocks.join('\n\n').trim()
}

/**
 * Useful cover-letter body starting from the salutation (e.g. "Sehr geehrte ..."),
 * omitting sender letterhead, recipient block, date, and subject line.
 */
export function extractLetterCopyText(doc: LetterDocument): string {
  const blocks: string[] = []

  if (!doc.salutation.hidden) {
    const salutation = unitFullText(doc.salutation)
    if (salutation) blocks.push(salutation)
  }

  for (const paragraph of doc.paragraphs) {
    if (paragraph.hidden) continue
    const text = unitFullText(paragraph)
    if (text) blocks.push(text)
  }

  const signoffLines: string[] = []
  if (!doc.closing.hidden) {
    const closing = unitFullText(doc.closing)
    if (closing) signoffLines.push(closing)
  }
  if (doc.signature.trim()) {
    signoffLines.push(doc.signature.trim())
  }
  if (signoffLines.length > 0) {
    blocks.push(signoffLines.join('\n'))
  }

  return blocks.join('\n\n').trim()
}

export function extractCopyableText(doc: ApplicationDocument): string {
  return doc.format === CV_FORMAT ? extractCvCopyText(doc) : extractLetterCopyText(doc)
}
