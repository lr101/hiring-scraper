# Auto-apply round 20: decided fixes

sol reviewed `5c4f3173`. Most findings come from profile replacement and vacancy-group
merges. Prefer the simple, structural fix. Every fix needs a test that fails without it.

## Durable receipts (items 1, 2, 3, 7)

1. **Receipts per job, not per group key.**
   - Change `auto_apply_send_receipts` to one row per **job id** in the vacancy group at
     receipt time: `job_id` unique, plus `vacancy_key`, `company_key`, `channel`,
     `first_attempt_at`, `claim_token`, and a nullable `auto_application_id`.
   - Eligibility refuses a vacancy if **any job in its current group** has a receipt.
     Group merges are then covered by construction, with no alias table.
   - Reminders use the same per-job lookup for "already notified" (see item 4).
2. **Forms marked sent write receipts.** Resolving a `form_ready` row as sent inserts
   the receipts in the same transaction.
3. **Rollback by claim token.**
   - The authorising commit writes the receipts with the row's `claim_token`.
   - A proven pre-DATA abort deletes receipts **by that token**. That works even if the
     ledger row is gone.
   - `confirm_not_sent` does the same.
4. **Reminder reservations independent of the ledger.**
   - At claim time, insert per-job reservations (`auto_apply_notified_jobs`: `job_id`
     PK, `claim_token`, `state` reserved|notified, `reserved_at`). Insert them with `ON
     CONFLICT DO NOTHING`; a conflict means the job is skipped.
   - On SMTP acceptance → `notified`, by token.
   - On a definite failure → delete by token.
   - On an ambiguous failure → keep as reserved; a later claim may re-send after the lease.
   - Replace `auto_apply_notified_vacancies` with this table.
5. **Profile deletion disables auto-apply.** When the profile is deleted, set the
   auto-apply settings to `enabled=false, mode='dry_run'` in the same transaction. Do this
   in the profile deletion path, or with a DB trigger if deletion is spread out. The user
   re-enables it explicitly. Receipts and reservations are kept.

## Sheet (item 4)

6. **Record import failures from every stage.** Wrap the whole import (fetch, parse,
   match, publish). On any exception: roll back, then in a new transaction record
   `last_error`/`last_attempt_failed`, but only if the sheet URL and the generation are
   still the ones this import started with. Never overwrite a newer success.

## Scheduling (items 5, 6)

7. **A stale-sheet deferral sets `next_attempt_at = now + 15 min`.** The worker does not
   count a deferral as progress for its no-sleep loop.
8. **The planner cursor advances past email-capacity skips.** A row skipped only
   because of email capacity still advances the cursor; the wrap revisits it later.

## Reminder SMTP (item 8)

9. **One AUTH attempt.** Do not call `SMTP.login()`. Pick one mechanism from the
   server's advertised list: `PLAIN` preferred, else `LOGIN`, else fail definitely. Call
   `server.auth(mechanism, authobject)` once, with the socket timeout set to the remaining
   budget. Use the same helper for the application email path if it uses `login()`.

## Inbox (items 9, 10)

10. **No suppression from truncated headers.** Suppress a digest only when the complete
    header block was parsed, meaning a blank-line separator was found within the fetched
    bytes. A truncated message is never suppressed and is processed normally.
11. **Rematch replies after a form thread is confirmed.** When a model check confirms a
    message as belonging to a form/email ledger row and records its Message-ID as a
    thread parent, find unmatched stored messages from the last 30 days whose
    `In-Reply-To`/`References` contain that ID. Re-run matching for them, bounded to
    50 messages.

## Docs

Update `docs/auto-apply.md`, `docs/auto-apply-inbox.md` and the CHANGELOG.
