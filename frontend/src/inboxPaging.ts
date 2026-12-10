// Paging helpers for the application inbox (review round 4, H1/H2).

/** Offset of the last page that still has items, or 0 when the list is empty. */
export function lastPageOffset(total: number, pageSize: number): number {
  if (total <= 0 || pageSize <= 0) return 0
  return Math.floor((total - 1) / pageSize) * pageSize
}

/** Clamp an offset after the list shrank (e.g. a mutation moved the last item out of this tab). */
export function clampInboxOffset(offset: number, total: number, pageSize: number): number {
  const safe = Math.max(0, Math.floor(offset))
  return Math.min(safe, lastPageOffset(total, pageSize))
}

/**
 * One abortable request per (tab, offset): starting a new one aborts the previous request, and a
 * response is applied only while it is still the latest.
 */
export class LatestRequest {
  private controller: AbortController | null = null
  private sequence = 0

  start(): { signal: AbortSignal; isCurrent: () => boolean } {
    this.controller?.abort()
    const controller = new AbortController()
    this.controller = controller
    const id = ++this.sequence
    return {
      signal: controller.signal,
      isCurrent: () => id === this.sequence && !controller.signal.aborted,
    }
  }

  abort(): void {
    this.controller?.abort()
    this.controller = null
    this.sequence += 1
  }
}

type InboxPage<T> = { items: T[]; total: number }

/**
 * Load a page; when the requested offset is past the end (the list shrank), load the clamped last
 * page instead. Returns the page together with the offset it was loaded from.
 */
export async function loadClampedPage<T>(
  fetchPage: (offset: number) => Promise<InboxPage<T>>,
  offset: number,
  pageSize: number,
): Promise<InboxPage<T> & { offset: number }> {
  const first = await fetchPage(offset)
  const clamped = clampInboxOffset(offset, first.total, pageSize)
  if (clamped !== offset && first.items.length === 0) {
    const page = await fetchPage(clamped)
    return { ...page, offset: clamped }
  }
  return { ...first, offset }
}
