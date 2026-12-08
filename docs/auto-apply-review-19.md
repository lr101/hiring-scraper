# Auto-apply round 19: decided fixes

sol reviewed `b775e785` against main. Every fix needs a test that fails without it.

## P1

1. **Send receipts survive profile replacement.**
   - New table `auto_apply_send_receipts`, with no FK to the profile: `vacancy_key`
     (unique), `company_key`, `channel`, `first_attempt_at`, `auto_application_id`
     (nullable, `ON DELETE SET NULL`).
   - Insert the receipt in the same transaction that sets `send_attempted = true` (the
     authorising commit).
   - The final authorisation check (and eligibility) refuses any vacancy with a receipt,
     whatever the profile.
   - Backfilling is not needed: unmerged. Amend `0054_auto_apply`.
2. **A stale or failed sheet defers live email.**
   - The last good imported rows stay in effect (check that a failed import never deletes
     or replaces them).
   - Live email authorisation is deferred (reason `sheet_stale`, retried next cycle) when
     any of these hold:
     - a sheet URL is configured and the latest import attempt failed;
     - the last successful import is older than `max(2 × import interval, 6 h)`;
     - no import has ever succeeded.
   - With no sheet URL configured, there is no deferral.
   - Run the check inside the authorising transaction.

## P2

3. **Reminders need the master switch.** The digest is sent only when auto-apply is
   enabled (`settings.enabled`), plus `NOTIFY_TO` and SMTP. It does **not** need live
   mode or `RADIUS_AUTO_APPLY_LIVE`, because a reminder to the user's own mailbox is not
   an application. The "nothing sent unless live" rule covers employer-facing sends.
   The user explicitly asked for reminders in dry-run. Update the test and the docs.
4. **Recheck and dedupe at claim time.** When claiming reminder rows:
   - Skip any row (set `notified_at` with `notify_skipped = true`, or a reason) whose job
     now has a Journey application, a sheet row, or an active company block.
   - Deduplicate by `vacancy_key` across modes: one reminder per vacancy ever. Use the
     notifications table or a per-vacancy notified marker.
5. **The quota applies only to the email channel.** Enforce the daily/weekly limit only
   when the resolved channel is `email`. `form_ready` is never deferred by quota.
6. **Reminder SMTP deadline.**
   - Before each SMTP command, set the socket timeout to the remaining time of the 60 s
     budget. If none remains, stop.
   - A 250 reply to DATA is delivered, even when it arrives late.
   - Any error after DATA started is *ambiguous*: retry later (a duplicate reminder is
     acceptable). Any error before DATA is a definite failure with backoff.
   - Test both.
7. **Digest suppression needs an exact, single Message-ID.** Suppress only if the
   message has exactly one `Message-ID` header whose whole value, stripped of
   surrounding whitespace, is exactly `<id>` and equals a recorded digest ID. Apply this on
   every parse path, including headers-only.
8. **Threading for manually completed forms.** A `form_ready` row the user marks as sent,
   in any mode, takes part in candidate and reply-chain matching like a live email row.
   Dry-run email previews stay excluded.
9. **Compose passes `RADIUS_APPLY_ADDRESS_ALIASES`** to the worker and API. List it in
   `.env.example`.

## P3

10. **Remove leftovers.**
    - Remove the screenshot surface: the column in `0054`, the API field and the
      frontend type/UI.
    - Rewrite the active docs (`docs/auto-apply.md`, `docs/auto-apply-inbox.md`,
      `docs/architecture.md`, `README.md`) so they describe only the v1 behaviour: no
      browser and no redirect handling.
    - The `auto-apply-review-*.md` history files stay as they are.
    - Grep for other leftovers of the removed browser path (env vars, settings, columns,
      UI strings) and remove them.
