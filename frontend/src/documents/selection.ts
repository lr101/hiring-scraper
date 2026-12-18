import { CV_FORMAT } from './types.ts'
import type { ApplicationDocument, CvDocument, Unit, UnitOrigin } from './types.ts'
import { updateUnitText, walkUnits } from './editing.ts'

export const MAX_SELECTED_UNITS = 25

export interface SelectionChip {
  key: string
  label: string
  unitIds: string[]
  kind: 'section' | 'entry' | 'unit'
}

export type GroupSelectionState = 'all' | 'some' | 'none'

function visible(units: Unit[], showHidden: boolean): Unit[] {
  return showHidden ? units : units.filter((unit) => !unit.hidden)
}

export function getSectionUnitIds(doc: CvDocument, sectionId: string, showHidden = false): string[] {
  const section = doc.sections.find((item) => item.id === sectionId)
  if (!section) return []
  const ids: string[] = []
  for (const unit of visible(section.units, showHidden)) {
    ids.push(unit.id)
  }
  for (const entry of section.entries) {
    for (const unit of visible(entry.intro, showHidden)) {
      ids.push(unit.id)
    }
    for (const unit of visible(entry.units, showHidden)) {
      ids.push(unit.id)
    }
  }
  return ids
}

export function getEntryUnitIds(doc: CvDocument, entryId: string, showHidden = false): string[] {
  for (const section of doc.sections) {
    const entry = section.entries.find((item) => item.id === entryId)
    if (!entry) continue
    const ids: string[] = []
    for (const unit of visible(entry.intro, showHidden)) {
      ids.push(unit.id)
    }
    for (const unit of visible(entry.units, showHidden)) {
      ids.push(unit.id)
    }
    return ids
  }
  return []
}

export function toggleUnitIds(
  selected: readonly string[],
  targetIds: readonly string[],
  maxCount = MAX_SELECTED_UNITS,
): string[] {
  const uniqueTargets: string[] = []
  for (const id of targetIds) {
    if (id && !uniqueTargets.includes(id)) uniqueTargets.push(id)
  }
  if (uniqueTargets.length === 0) return [...selected]

  const currentSet = new Set(selected)
  const allPresent = uniqueTargets.every((id) => currentSet.has(id))
  if (allPresent) {
    const removeSet = new Set(uniqueTargets)
    return selected.filter((id) => !removeSet.has(id))
  }

  const next = [...selected]
  for (const id of uniqueTargets) {
    if (next.length >= maxCount) break
    if (!currentSet.has(id)) {
      currentSet.add(id)
      next.push(id)
    }
  }
  return next
}

export function removeUnitIds(selected: readonly string[], targetIds: readonly string[]): string[] {
  if (targetIds.length === 0) return [...selected]
  const removeSet = new Set(targetIds)
  return selected.filter((id) => !removeSet.has(id))
}

export function pruneSelection(
  doc: ApplicationDocument,
  selected: readonly string[],
  showHidden = false,
): string[] {
  if (selected.length === 0) return []
  const valid = new Set(
    walkUnits(doc)
      .filter((unit) => showHidden || !unit.hidden)
      .map((unit) => unit.id),
  )
  const next = selected.filter((id) => valid.has(id))
  return next.length === selected.length ? [...selected] : next
}

export function groupSelectionState(
  selectedSet: ReadonlySet<string>,
  groupIds: readonly string[],
): GroupSelectionState {
  if (groupIds.length === 0) return 'none'
  let count = 0
  for (const id of groupIds) {
    if (selectedSet.has(id)) count += 1
  }
  if (count === 0) return 'none'
  return count === groupIds.length ? 'all' : 'some'
}

function truncateLabel(text: string, maxLen = 26): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  if (!clean) return 'Empty item'
  return clean.length > maxLen ? `${clean.slice(0, maxLen - 1).trimEnd()}…` : clean
}

function unitSnippet(unit: Unit, fallback: string): string {
  if (unit.lead_in.trim()) return truncateLabel(unit.lead_in, 24)
  if (unit.text.trim()) return truncateLabel(unit.text, 24)
  return fallback
}

export function describeUnitLabel(doc: ApplicationDocument, unitId: string): string {
  if (doc.format === CV_FORMAT) {
    if (doc.headline.id === unitId) return 'Headline'
    for (const section of doc.sections) {
      const sectionName = section.title.trim() || section.kind
      for (const unit of section.units) {
        if (unit.id === unitId) {
          return section.units.length === 1 && section.entries.length === 0
            ? sectionName
            : `${sectionName}: ${unitSnippet(unit, 'item')}`
        }
      }
      for (const entry of section.entries) {
        const entryName = entry.locked.company.trim() || entry.locked.title.trim() || entry.label.trim() || sectionName
        for (const unit of [...entry.intro, ...entry.units]) {
          if (unit.id === unitId) return `${truncateLabel(entryName, 20)}: ${unitSnippet(unit, 'bullet')}`
        }
      }
    }
    return 'Section'
  }
  if (doc.subject.id === unitId) return 'Subject'
  if (doc.salutation.id === unitId) return 'Salutation'
  if (doc.closing.id === unitId) return 'Closing'
  const idx = doc.paragraphs.findIndex((unit) => unit.id === unitId)
  if (idx >= 0) return `Paragraph ${idx + 1}`
  return 'Paragraph'
}

export function describeSelectionChips(
  doc: ApplicationDocument,
  selectedIds: readonly string[],
  showHidden = false,
): SelectionChip[] {
  if (selectedIds.length === 0) return []
  const selectedSet = new Set(selectedIds)
  const consumed = new Set<string>()
  const chips: SelectionChip[] = []

  if (doc.format === CV_FORMAT) {
    if (selectedSet.has(doc.headline.id)) {
      consumed.add(doc.headline.id)
      chips.push({ key: doc.headline.id, label: 'Headline', unitIds: [doc.headline.id], kind: 'unit' })
    }
    for (const section of doc.sections) {
      const secIds = getSectionUnitIds(doc, section.id, showHidden)
      const secTitle = section.title.trim() || section.kind
      if (secIds.length > 0 && secIds.every((id) => selectedSet.has(id))) {
        secIds.forEach((id) => consumed.add(id))
        chips.push({
          key: `section:${section.id}`,
          label: secIds.length > 1 ? `${truncateLabel(secTitle, 22)} (${secIds.length})` : truncateLabel(secTitle, 24),
          unitIds: secIds,
          kind: 'section',
        })
        continue
      }
      for (const unit of visible(section.units, showHidden)) {
        if (selectedSet.has(unit.id) && !consumed.has(unit.id)) {
          consumed.add(unit.id)
          chips.push({
            key: unit.id,
            label: unitSnippet(unit, truncateLabel(secTitle, 22)),
            unitIds: [unit.id],
            kind: 'unit',
          })
        }
      }
      for (const entry of section.entries) {
        const entryIds = getEntryUnitIds(doc, entry.id, showHidden)
        const entryTitle = entry.locked.company.trim() || entry.locked.title.trim() || entry.label.trim() || secTitle
        if (entryIds.length > 0 && entryIds.every((id) => selectedSet.has(id))) {
          entryIds.forEach((id) => consumed.add(id))
          chips.push({
            key: `entry:${entry.id}`,
            label: entryIds.length > 1 ? `${truncateLabel(entryTitle, 20)} (${entryIds.length})` : truncateLabel(entryTitle, 22),
            unitIds: entryIds,
            kind: 'entry',
          })
          continue
        }
        for (const unit of [...visible(entry.intro, showHidden), ...visible(entry.units, showHidden)]) {
          if (selectedSet.has(unit.id) && !consumed.has(unit.id)) {
            consumed.add(unit.id)
            chips.push({
              key: unit.id,
              label: unitSnippet(unit, truncateLabel(entryTitle, 20)),
              unitIds: [unit.id],
              kind: 'unit',
            })
          }
        }
      }
    }
    return chips
  }

  if (selectedSet.has(doc.subject.id)) {
    chips.push({ key: doc.subject.id, label: 'Subject', unitIds: [doc.subject.id], kind: 'unit' })
  }
  if (selectedSet.has(doc.salutation.id)) {
    chips.push({ key: doc.salutation.id, label: 'Salutation', unitIds: [doc.salutation.id], kind: 'unit' })
  }
  doc.paragraphs.forEach((unit, idx) => {
    if ((showHidden || !unit.hidden) && selectedSet.has(unit.id)) {
      chips.push({ key: unit.id, label: `Paragraph ${idx + 1}`, unitIds: [unit.id], kind: 'unit' })
    }
  })
  if (selectedSet.has(doc.closing.id)) {
    chips.push({ key: doc.closing.id, label: 'Closing', unitIds: [doc.closing.id], kind: 'unit' })
  }
  return chips
}

export function applyUnitUpdates<T extends ApplicationDocument>(
  doc: T,
  updates: ReadonlyArray<{ unitId: string; text: string }>,
  origin: UnitOrigin = 'user',
): T {
  let next = doc
  for (const item of updates) {
    next = updateUnitText(next, item.unitId, item.text, origin)
  }
  return next
}
