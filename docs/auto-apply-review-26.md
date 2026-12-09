# Auto-apply round 26: rescan boundary

sol reviewed `d3e64421`.
- Default configuration: ready.
- Live mode: ready.
- The inbox: 2 findings, both about the rescan after a generation change.

1. **Persist a rescan boundary.**
   - When the inbox detects a generation change (a UIDVALIDITY change or a folder
     change), record `rescan_boundary_uid` on the cursor row: the highest UID that existed
     at detection time (`UIDNEXT - 1`, or the max UID from a `UID SEARCH`).
   - Store it, and keep it until the rescan has covered every UID up to the boundary.
     It must survive across polls and pages.
2. **Inside the boundary (UID ≤ boundary), rescan rows:**
   - A digest merge (equal non-null `raw_sha256`, each stored row at most once) rekeys
     the stored row as now. There is no new effect.
   - A row that does not merge is stored as **review-only**: no automatic Journey or
     ledger effect, `needs_review_reason = 'rescan_unverified'`, and no model check
     queued. The user can still assign/confirm it manually.
3. **Beyond the boundary (UID > boundary): normal new deliveries.** There is never a
   digest merge; they are stored as new rows with the normal effect pipeline.
4. When the rescan reaches the boundary, clear it.
5. **Tests:**
   - sol's reproduction: a rejection is polled, Journey moves back, then a folder or
     UIDVALIDITY change and a rescan of the same message with the Message-ID missing or
     rewritten. Expected: no second effect, the row is review-only. Run it with and without
     authserv, and including the second page.
   - A byte-identical new delivery after the rescan completed is a separate new row, and
     the old row keeps its UID.
   - The boundary persists across polls.

Schema: amend `0054_auto_apply` (cursor column). Docs: update `docs/auto-apply-inbox.md`
and the CHANGELOG.
