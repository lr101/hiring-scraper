# Auto-apply round 30: inbox progress and error classes

sol reviewed `0ad460cc`.
- Default configuration: ready.
- Live mode: ready.
- The inbox: 3 findings plus a model-deadline note.

Every fix needs a test that fails without it.

1. **Persist each message before fetching the next.**
   - Use a chunk size of 1: store and commit each fetched message, then advance the
     cursor, before fetching the next body.
   - Before fetching any body, check the poll deadline. A body whose fetch completed is
     always persisted, even if the deadline passed during its fetch. Persisting one
     message is bounded and short.
   - Test: 7 s per body with a 60 s budget makes progress on every poll.
2. **Quarantine only message-specific DB errors.**
   - Quarantine (an `unparseable` row) only on `DataError` (SQLSTATE class 22) and a
     non-duplicate `IntegrityError` (class 23).
   - **Every other** DB error stops the poll before the UID with `partial_error = 'db'`.
     That covers classes 08, 40, 53, 55, 57, 58, XX, and unknown errors.
   - Test: `53100` → retried after it clears.
3. **Cross-folder copies of applied messages need review.** When a newly stored message
   in account A:
   - has no reliable Message-ID (missing or generated),
   - and its `raw_sha256` equals that of a row in another folder of the same account
     that already had an automatic effect,

   store it, but make it review-only (`needs_review_reason = 'possible_copy'`): no
   automatic effect, no model check. Keep both rows. A message with a reliable
   Message-ID already goes to review through `duplicate_message_id`; check that this
   holds across folders as well.
4. **Model deadline gate.** Immediately before each model invocation, check the poll
   deadline. If it has passed, do not start the call; it stays pending.

Docs: update `docs/auto-apply-inbox.md` and the CHANGELOG. Add a UI label for
`possible_copy` if review reasons are labelled.
