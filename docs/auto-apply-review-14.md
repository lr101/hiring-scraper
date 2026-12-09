# Auto-apply review round 14: decided fixes

sol re-checked `ee924a18`.
- Default configuration: ready.
- Live email (email channel only): ready.
- Live forms (F3b, F3c) and inbox (I2a): not ready.

Every fix needs a test that fails without it.

## Live forms (start-URL prefetch)

1. **Ambiguous paths stop the chain (F3b).**
   - Before every prefetch GET, including the first, reject the URL as
     `redirect_chain_failed` if its path is ambiguous. A path is ambiguous when any of
     these hold:
     - any segment equals `.` or `..` after case-insensitive percent-decoding of
       `%2e`;
     - it contains a backslash, `%2f`, `%5c` or `%00`.

     Do not try to replicate the client's normalisation; stopping is the outcome.
   - The loop key stays the fragment-free canonical URL.
2. **Loop check before cap (F3b).** For each redirect response, resolve the target and
   check it in this order:
   1. invalid or missing target (item 3);
   2. ambiguous path (item 1);
   3. already visited → `redirect_loop`;
   4. cap reached → `redirect_chain_failed`.
3. **Invalid or missing redirect targets are terminal (F3c).**
   - A 3xx with a missing, empty or whitespace-only `Location` ends
     `redirect_chain_failed`. So does a `Location` that `urljoin`/`urlsplit` rejects
     (`ValueError`), and one that has no hostname after resolution.
   - Wrap the whole prefetch so that **any** exception after the first GET was attempted
     becomes the terminal `redirect_chain_failed` outcome. It is never transient, and the
     worker never retries the start GET.
   - An exception before the first GET is attempted stays transient, as before.
   - In dry-run the outcome is `dry_run_done` with the same reason.
   - Add a test at the `execute_form_application` level that the ledger does not
     schedule a retry.

## Inbox

4. **Reject padded QP soft breaks (I2a).** Before QP-decoding any returned part or
   leaf, scan the raw encoded bytes for `=` followed by one or more spaces/tabs and then
   CR/LF (a padded soft break). If one is found, the report is malformed. Add the
   false-bounce reproduction (commented CTE token plus a padded soft break inside a
   `Subject` that hides a `Message-ID`) as a PostgreSQL test, with and without authserv:
   the ledger row stays unchanged.

## Docs

Update `docs/auto-apply.md` / `docs/auto-apply-inbox.md` and add a CHANGELOG line.
