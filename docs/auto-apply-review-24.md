# Auto-apply round 24: decided fixes

sol reviewed `a33a8fbb`. 4 findings. Every fix needs a test that fails without it.

1. **One snapshot for the pre-DATA re-check (application email).**
   - Run the whole pre-DATA read inside a single `REPEATABLE READ READ ONLY` transaction,
     so every lookup (gates, channels, claim, Journey, sheet, company blocks, receipts)
     sees one consistent snapshot.
   - Bound it with `SET LOCAL statement_timeout = '5s'`, and abort before DATA on a
     timeout.
   - A commit after the snapshot is taken falls in the accepted millisecond window. Keep
     the docs wording as is, but mention the snapshot.
   - Test: a commit that lands between two of the lookups is either fully seen or fully
     unseen. Inject commits as in sol's reproduction: during the job lookup, and during the
     sheet lookup.
2. **Same for the reminder pre-DATA check.** Read the master switch and the ownership
   inputs (profile email) in one `REPEATABLE READ READ ONLY` transaction.
3. **The fingerprint includes the thread headers.**
   - The new fingerprint covers sender, date, subject, body hash, the Message-ID (exact,
     or the empty marker), and the normalised `In-Reply-To` and `References` ID lists.
   - The legacy fallback only counts as a duplicate when the stored row's `In-Reply-To`
     and `References` equal the new message's (as well as the existing Message-ID rule).
4. **Hash the full Message-ID.**
   - The exact-ID extraction must not discard IDs because they are long. Accept any
     syntactically valid ID up to the header line limit (998 characters).
   - The fingerprint hashes the **complete** ID.
   - When the stored `message_id` may be truncated (length ≥ the storage cap), skip the
     legacy dedupe entirely: store as new and never overwrite.
   - Test: two IDs that share their first 512 characters → two rows.

Docs: update `docs/auto-apply.md` / `docs/auto-apply-inbox.md` and the CHANGELOG.
