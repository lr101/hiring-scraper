# Auto-apply round 25: simpler inbox dedupe

sol reviewed `693badde`.
- Default configuration: ready.
- Live mode (email channel and form reminders): ready.
- The inbox (both modes): 3 findings, all in fingerprint dedupe.

The fingerprint rules keep growing edge cases. Replace them with a structural rule.

1. **Remove the legacy fingerprint fallback entirely.** This branch is unmerged, so no
   production rows carry legacy fingerprints. Delete the legacy path, the truncation
   guards that only served it, and their tests.
2. **Within one mailbox generation (same UIDVALIDITY), the identity is the UID.**
   - Rows are unique on `(mailbox, uidvalidity, uid)`.
   - No content-based merging inside a generation: two deliveries with different UIDs
     are always two rows.
   - The cursor logic stays as it is.
3. **Across generations (a UIDVALIDITY change), merge only on the full raw digest.**
   - Store `raw_sha256`: the SHA-256 of the complete raw message bytes as fetched. For a
     truncated or oversized fetch, use NULL; it never merges.
   - After a UIDVALIDITY change, a message is the same as a stored one only if
     `raw_sha256` is equal and non-null. Then update the stored row's UID/UIDVALIDITY.
   - Otherwise insert a new row.
   - Do not overwrite effects or classification on a merge.
4. The Message-ID handling for digest suppression stays strict (round 19/20). Duplicate
   Message-ID detection for review (`duplicate_message_id`) may stay as a review flag
   only; it never merges or drops a row.
5. **Tests (each failing on the old code where applicable):**
   - sol's three reproductions: an added second parent; long IDs with a trailing comment;
     ID-less mails differing after 2,048 characters. Each must give separate rows.
   - A UIDVALIDITY change with identical raw bytes merges.
   - A UIDVALIDITY change with different raw bytes does not.
   - A truncated fetch never merges.

Schema: amend `0054_auto_apply` (`raw_sha256` column, the unique index on
mailbox/uidvalidity/uid, and dropping the fingerprint column/index if it is no longer
used). Docs: update `docs/auto-apply-inbox.md` and the CHANGELOG.
