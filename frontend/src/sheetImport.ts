export type SheetImportResult = {
  imported: number
  matched: number
  coalesced?: boolean
  discarded?: boolean
}

export function sheetImportMessage(result: SheetImportResult): string {
  if (result.coalesced) {
    return 'A sheet import is already running. Its results will appear when it finishes.'
  }
  if (result.discarded) {
    return 'A newer import has already finished. Showing its latest results.'
  }
  return `Imported ${result.imported} rows (${result.matched} matched to Radius jobs).`
}
