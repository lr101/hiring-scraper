import { useRef, useState } from 'react'
import type React from 'react'

export const DISMISS_DISTANCE = 96

/**
 * Mail-style swipe left to dismiss a list row. Returns handlers for the sliding element, the
 * current offset, and whether the row is leaving. Vertical scrolls and clicks pass through.
 */
export function useSwipeDismiss({ enabled, onDismiss }: { enabled: boolean; onDismiss: () => Promise<boolean> }) {
  const [offset, setOffset] = useState(0)
  const [leaving, setLeaving] = useState(false)
  const drag = useRef<{ x: number; y: number; id: number; active: boolean } | null>(null)
  const swiped = useRef(false)

  async function dismiss() {
    setLeaving(true)
    setOffset(-window.innerWidth)
    if (!await onDismiss()) {
      setLeaving(false)
      setOffset(0)
    }
  }

  const handlers = {
    onPointerDown(event: React.PointerEvent<HTMLElement>) {
      if (!enabled || leaving || event.button !== 0) return
      if ((event.target as HTMLElement).closest('select, a, input, textarea')) return
      drag.current = { x: event.clientX, y: event.clientY, id: event.pointerId, active: false }
    },
    onPointerMove(event: React.PointerEvent<HTMLElement>) {
      const current = drag.current
      if (!current || current.id !== event.pointerId) return
      const dx = event.clientX - current.x
      const dy = event.clientY - current.y
      if (!current.active) {
        if (Math.abs(dy) > 10 && Math.abs(dy) > Math.abs(dx)) { drag.current = null; return }
        if (dx > -10 || Math.abs(dx) < Math.abs(dy) * 1.3) return
        current.active = true
        event.currentTarget.setPointerCapture(event.pointerId)
      }
      setOffset(Math.max(-220, Math.min(0, dx)))
    },
    onPointerUp(event: React.PointerEvent<HTMLElement>) { end(event) },
    onPointerCancel(event: React.PointerEvent<HTMLElement>) { end(event) },
    onClickCapture(event: React.MouseEvent<HTMLElement>) {
      if (!swiped.current) return
      swiped.current = false
      event.preventDefault()
      event.stopPropagation()
    },
  }

  function end(event: React.PointerEvent<HTMLElement>) {
    const current = drag.current
    drag.current = null
    if (!current?.active || current.id !== event.pointerId) return
    swiped.current = true
    if (event.type === 'pointerup' && offset <= -DISMISS_DISTANCE) void dismiss()
    else setOffset(0)
  }

  const style = offset ? { transform: `translateX(${offset}px)`, transition: drag.current ? 'none' : undefined } : undefined
  return { offset, leaving, handlers, style, dismiss, armed: offset <= -DISMISS_DISTANCE }
}
