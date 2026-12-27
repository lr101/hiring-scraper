import { useCallback, useEffect, useRef, useState } from 'react'
import {
  ApplicationHttpError, applicationRequest, incomingDocument, jsonRequest,
} from './applicationDocuments.ts'
import type { ApplicationDocument, Finding } from './documents/types.ts'
import { findUnitById } from './documents/editing.ts'
import type { SavedDocument, Version } from './applicationDocuments.ts'

type HeldDraft = { id: string; findings: Finding[]; stale_inputs?: boolean }
type Draft = {
  saved: SavedDocument
  body: ApplicationDocument
  dismissed: string[]
  held?: HeldDraft
}

export type DraftFlushResult<TSaved = SavedDocument> = {
  ok: boolean
  saved: TSaved | null
}

export async function flushDraftCoordinator<TSaved>(controller: {
  cancelPendingTimer: () => void
  awaitInFlight: () => Promise<void>
  getSnapshot: () => { saved: TSaved; dirty: boolean; blocked: boolean } | null
  saveNow: () => Promise<number | undefined>
  maxAttempts?: number
}): Promise<DraftFlushResult<TSaved>> {
  controller.cancelPendingTimer()
  const maxAttempts = controller.maxAttempts ?? 5
  for (let attempt = 0; attempt < maxAttempts; attempt++) {
    await controller.awaitInFlight()
    const snapshot = controller.getSnapshot()
    if (!snapshot) return { ok: true, saved: null }
    if (snapshot.blocked) return { ok: false, saved: snapshot.saved }
    if (!snapshot.dirty) return { ok: true, saved: snapshot.saved }
    const version = await controller.saveNow()
    if (version === undefined) {
      const latest = controller.getSnapshot()
      return { ok: false, saved: latest?.saved ?? snapshot.saved }
    }
  }
  const latest = controller.getSnapshot()
  return {
    ok: Boolean(!latest || (!latest.blocked && !latest.dirty)),
    saved: latest?.saved ?? null,
  }
}

function fromSaved(saved: SavedDocument): Draft {
  return { saved, body: saved.body, dismissed: [] }
}

const hasEdits = (draft: Draft) => draft.body !== draft.saved.body || draft.dismissed.length > 0

function visibleFindings(draft: Draft) {
  return (draft.held?.findings ?? draft.saved.findings).filter(finding => {
    if (draft.dismissed.includes(finding.id)) return false
    if (!finding.unit_id || draft.held) return true
    const prior = findUnitById(draft.saved.body, finding.unit_id)
    const edited = findUnitById(draft.body, finding.unit_id)
    return edited && prior?.text === edited.text && prior?.lead_in === edited.lead_in
  })
}

export function useApplicationDraft(url: string) {
  const [draft, setDraft] = useState<Draft | null>(null)
  const state = useRef<Draft | null>(null)
  const [saving, setSaving] = useState(false)
  const inFlight = useRef(false)
  const inFlightPromise = useRef<Promise<number | undefined> | null>(null)
  const debounceTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const deferred = useRef<SavedDocument | null>(null)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const [remote, setRemote] = useState<SavedDocument | null>(null)
  const blocked = useRef(false)

  const replace = useCallback((next: Draft | null) => {
    state.current = next
    setDraft(next)
  }, [])

  const receive = useCallback((incoming: SavedDocument | null) => {
    if (!incoming) {
      if (state.current && !hasEdits(state.current) && !inFlight.current) replace(null)
      return
    }
    if (inFlight.current) {
      if (!deferred.current || deferred.current.created_at <= incoming.created_at) deferred.current = incoming
      return
    }
    const current = state.current
    switch (current ? incomingDocument(current.saved, incoming, hasEdits(current)) : 'replace') {
      case 'replace':
        replace(fromSaved(incoming))
        setError('')
        break
      case 'metadata':
        if (current) replace({ ...current, saved: { ...incoming, body: current.saved.body } })
        break
      case 'conflict':
        blocked.current = true
        setConflict(true)
        setRemote(previous => !previous || incoming.created_at >= previous.created_at ? incoming : previous)
        break
    }
  }, [replace])

  const save = useCallback(async (overwrite?: SavedDocument) => {
    const snapshot = state.current
    if (!snapshot || inFlight.current || (blocked.current && !overwrite)) return
    if (!overwrite && !hasEdits(snapshot)) return snapshot.saved.version
    inFlight.current = true
    setSaving(true)
    setError('')
    if (overwrite) {
      blocked.current = false
      setConflict(false)
      setRemote(null)
    }
    const previous = overwrite ?? snapshot.saved
    const run = (async (): Promise<number | undefined> => {
      try {
        const result = await applicationRequest<Pick<Version, 'version' | 'revision' | 'created_at'>>(url, jsonRequest('PUT', {
          expected_version: previous.version,
          expected_revision: previous.revision,
          body: snapshot.body,
          dismissed_findings: snapshot.dismissed,
          ...(snapshot.held ? { held_task_id: snapshot.held.id } : {}),
        }, AbortSignal.timeout(20000)))
        const current = state.current!
        const saved: SavedDocument = {
          ...previous, ...result, body: snapshot.body,
          findings: visibleFindings({ ...snapshot, saved: previous }),
          language: snapshot.body.language, origin: 'user',
          stale_inputs: previous.stale_inputs || Boolean(snapshot.held?.stale_inputs),
        }
        replace({
          ...current, saved,
          dismissed: current.dismissed.filter(id => !snapshot.dismissed.includes(id)),
          held: current.held === snapshot.held ? undefined : current.held,
        })
        return result.version
      } catch (reason) {
        if (reason instanceof ApplicationHttpError && reason.status === 409) {
          blocked.current = true
          setConflict(true)
        } else {
          setError(reason instanceof Error ? reason.message : 'Could not save this document.')
        }
        return undefined
      } finally {
        inFlight.current = false
        inFlightPromise.current = null
        setSaving(false)
        const incoming = deferred.current
        deferred.current = null
        if (incoming) receive(incoming)
      }
    })()
    inFlightPromise.current = run
    return run
  }, [receive, replace, url])

  const flush = useCallback(() => flushDraftCoordinator({
    cancelPendingTimer: () => {
      if (debounceTimer.current !== null) {
        clearTimeout(debounceTimer.current)
        debounceTimer.current = null
      }
    },
    awaitInFlight: async () => {
      if (inFlightPromise.current) await inFlightPromise.current
    },
    getSnapshot: () => {
      const current = state.current
      if (!current) return null
      return {
        saved: current.saved,
        dirty: hasEdits(current),
        blocked: blocked.current,
      }
    },
    saveNow: () => save(),
  }), [save])

  const dirty = draft ? hasEdits(draft) : false
  const body = draft?.body
  const dismissed = draft?.dismissed
  useEffect(() => {
    if (!dirty || saving || conflict || error) return
    const timer = setTimeout(() => {
      debounceTimer.current = null
      void save()
    }, 700)
    debounceTimer.current = timer
    return () => {
      clearTimeout(timer)
      if (debounceTimer.current === timer) debounceTimer.current = null
    }
  }, [body, dismissed, conflict, dirty, error, save, saving])

  function edit(body: ApplicationDocument) {
    const current = state.current
    if (current) replace({ ...current, body, held: undefined })
    setError('')
  }

  function dismiss(finding: Finding) {
    const current = state.current
    if (current) replace({ ...current, dismissed: [...current.dismissed, finding.id] })
    setError('')
  }

  function adopt(body: ApplicationDocument, held: HeldDraft) {
    const current = state.current
    if (current) replace({ ...current, body, held, dismissed: [] })
    setError('')
  }

  function reload(saved: SavedDocument) {
    blocked.current = false
    setConflict(false)
    setRemote(null)
    setError('')
    replace(fromSaved(saved))
  }

  return {
    draft, body, dirty, saving, error, conflict, remote, receive, edit, dismiss, adopt, reload, save, flush,
    findings: draft ? visibleFindings(draft) : [],
  }
}
