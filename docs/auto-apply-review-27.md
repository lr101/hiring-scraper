# Auto-apply round 27: inbox poll robustness

sol reviewed `cadbc170`.
- Default configuration: ready.
- Live mode: ready.
- The inbox: 3 findings.

Every fix needs a test that fails without it.

1. **Persist the generation before fetching.** As soon as a generation change is detected
   and the boundary is known, commit all of these to the cursor in their own short
   transaction, **before** fetching any message:
   - the new folder/UIDVALIDITY,
   - `rescan_boundary_uid`,
   - `rescan_since` (item 3),
   - a resume UID of 0.

   A retry then reuses the stored boundary and never recomputes it.
2. **One inbox poll at a time.**
   - At the start of a poll, before reading the cursor, take
     `pg_try_advisory_lock(<inbox poll key>)` on a dedicated session connection. Hold it
     through ingestion and the cursor commit, then release it.
   - If the lock is busy, skip this poll (`poll_busy`), and do nothing.
   - This lock is separate from the E1 authorise lock, and holding it across IMAP I/O is
     intended. Never take the authorise lock while waiting on this one in a way that could
     deadlock: inside the poll, the authorise lock is only taken briefly for effects, as
     now. Document the order.
   - Model retries that apply effects also run under this lock, or are already serialised
     by it.
3. **A stable rescan window.**
   - Persist `rescan_since` (the SEARCH SINCE date) when the generation change is detected.
   - Reuse it for every poll until the boundary is cleared. Never recompute it from
     `now()` during a rescan.
   - The first-ever poll does the same (persist its SINCE date until the initial scan
     completes).
4. **Tests:**
   - sol's three reproductions:
     - a failed first fetch, then a retry with a new delivery after detection: the new
       delivery is not merged;
     - overlapping initial polls: there is no double rejection;
     - a retry across midnight: the message on the oldest day is still fetched.
   - Run each with and without authserv where relevant.

Schema: amend `0054_auto_apply` (cursor columns). Docs: update `docs/auto-apply-inbox.md`
(include the lock order) and the CHANGELOG.
