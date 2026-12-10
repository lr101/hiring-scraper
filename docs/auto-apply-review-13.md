# Auto-apply review round 13: decided fixes

sol re-checked `d4c3c17d`.
- Default configuration: ready.
- Live email (email channel only): ready.
- Live forms (F3a–c) and inbox (I2a, I2b): not ready.

Every fix needs a test that fails without it.

## Live forms: one redirect path, no fallback

1. **Remove the routed redirect fallback (F3c).** If the pre-`goto` prefetch fails, the
   session does **not** fall back to following redirects in the route handler. It ends
   `needs_manual` (`redirect_chain_failed`); in dry-run, `dry_run_done` with the same
   reason. Delete the fallback code and its hop-disposal path. The recorded first
   request is fulfilled only from a successful prefetch.
2. **One shared egress check before every prefetch GET (F3a).** Before each GET,
   **including the first**, parse the URL. Then:
   - Lowercase the scheme; it must be `http` or `https`.
   - The hostname must be present.
   - Run the same LinkedIn and public-host checks `_route` uses, through one shared
     function that both call.
   - Make the case-sensitive prefix tests elsewhere use the parsed, lowercased scheme
     too.
3. **No repeats, short chain (F3b).**
   - At most 5 hops.
   - Track the fragment-free canonical network URLs already requested. A hop whose
     fragment-free URL was already requested stops the chain at once, without
     requesting it again, and the session ends `needs_manual` (`redirect_loop`).
   - Any failure after the first request is attempted also ends `needs_manual`. Never
     retry a GET.

## Inbox

4. **Parsed CTE token everywhere (I2a).**
   - Derive the transfer encoding from the structured parse (`policy.default`
     `Content-Transfer-Encoding` header's `.cte`, lowercased, comments removed), not
     from raw string comparison.
   - Select the decoder from that token: strict base64 (`validate=True`), strict QP, or
     identity for `7bit`/`8bit`/`binary`. Any other token is malformed.
   - Use this for the returned-part decoder and the leaf decoder alike. Raw
     `Message-ID` matching stays unchanged.
5. **Budget: reaching the limit fails; count every node (I2b).**
   - Change the check so `used >= limit` is malformed (the report must stay strictly
     under the budget).
   - Charge the headers-only returned node (`text/rfc822-headers` /
     `message/global-headers`) to the same budget.
   - Add exact-limit fixtures for both delivery-status types.

## Docs

Update `docs/auto-apply.md` / `docs/auto-apply-inbox.md`: say that start URLs with
redirect loops or failing chains go to manual handling. Add a CHANGELOG line.
