# Auto-apply round 29: per-account cursors, incremental persistence

sol reviewed `0bfb41a3`.
- Default configuration: ready.
- Live mode: ready.
- The inbox: 3 findings.

Every fix needs a test that fails without it.

1. **One cursor per account.**
   - Make `auto_apply_inbox_state` keyed by `account_id`: one row per account, keeping all
     cursor fields (folder, uidvalidity, last uid, boundary, rescan_since, initial_scan,
     errors).
   - Switching accounts loads that account's row, or creates a fresh first-scan row.
   - Switching back resumes the stored cursor. If the account's UIDVALIDITY or folder has
     changed since, apply the generation-change rules (boundary plus review-only for
     non-merging rows).
   - The settings/status API shows the active account's row only.
2. **Persist while fetching.**
   - Ingest and commit fetched messages in chunks of at most 10 (or after each message,
     if simpler) **inside** the fetch loop.
   - After each committed chunk, advance the cursor to the highest UID in it, ordered by
     UID with no gaps: a failure stops before the failed UID.
   - A deadline then loses at most the uncommitted chunk, and the next poll resumes from
     the committed cursor.
   - Model checks run after fetching as now, but within the remaining budget. Pending
     ones carry over.
3. **Transient DB errors are partial failures, not quarantine.** During ingestion,
   SQLAlchemy `OperationalError`/`DBAPIError` with transient SQLSTATEs (serialization
   failure `40001`, deadlock `40P01`, lock timeout `55P03`, query canceled `57014`,
   connection errors) make the poll stop **before** that UID with `partial_error = 'db'`.
   The message is retried next poll. Only message-content parse failures produce
   `unparseable` rows.

Schema: amend `0054_auto_apply`. Docs: update `docs/auto-apply-inbox.md` and the CHANGELOG.
