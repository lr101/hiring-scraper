# Auto-apply round 28: inbox scan correctness

sol reviewed `dbb2b00a`.
- Default configuration: ready.
- Live mode: ready.
- The inbox: 4 findings.

Every fix needs a test that fails without it.

1. **Deadline exits are partial.** Every early exit of the fetch loop records
   `partial_error = 'timeout'`, so `rescan_since` is never cleared. That covers the
   deadline after SEARCH, after metadata, and anywhere before the full result set is
   processed. Audit all `break`/`return` paths in the loop the same way.
2. **The date filter applies only through the boundary.**
   - Search `UID 1:<boundary> SINCE <rescan_since>` for the rescan part. If there is
     no boundary (first scan), use `SINCE` for UIDs up to the first-scan high-water mark
     recorded with `rescan_since`.
   - Search `UID <max(boundary, cursor)+1>:*` with **no** date filter.
   - Union the two result sets, sort by UID, then page.
   - On the first-ever scan, record `rescan_boundary_uid` = the max UID at detection, as
     for a generation change, so the same split applies. Rows from the first scan follow
     the existing first-poll rules; do not make them review-only unless they already were.
3. **The poll lock uses its own connection.** Open the advisory-lock connection with a
   dedicated engine/connection (`NullPool`, the same DSN), not from the app session pool.
   Close it after unlocking.
4. **An account-scoped cursor and delivery key.**
   - Compute `account_id = sha256(lower(host) + ':' + port + ':' + lower(username))[:32]`.
   - Add an `account_id` column to `auto_apply_inbox_state` and `application_emails`.
   - The cursor is per `account_id`.
   - The delivery unique key becomes `(account_id, folder, uidvalidity, uid)`.
   - An account change means a fresh cursor (first-scan rules).
   - Raw-digest merges never cross accounts.
   - Never log or return the username.

Schema: amend `0054_auto_apply`. Docs: update `docs/auto-apply-inbox.md` and the CHANGELOG.
