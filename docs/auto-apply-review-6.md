# Auto-apply: review round 6 (sol re-check of round 5 at 75d5cf83) and the fix plan

sol's verdict:
- **Default configuration:** safe to ship.
- **Live email, live forms and inbox polling:** not yet safe.

This round fixes the three new P1 findings and the partial items that touch the hard rules.
Every fix fails closed: when in doubt, the job goes to manual handling or review.

## P1

1. **Email address parsing never shortens an address.**
   - Undo the round-5 "a capitalised word after a lowercase domain ends the address" heuristic.
   - Extract addresses with a standard pattern, then validate the domain with the public suffix
     list (it must have a registrable domain).
   - If the text right after the address is a letter that the pattern did not consume (i.e. the
     boundary is ambiguous, as in `jobs@acme.de.Send`), do **not** guess: the address is
     ambiguous, and the job gets no email channel.
   - Tests: `jobs@acme.de.Hiring.example` stays complete (or is rejected), and is never
     `jobs@acme.de`; `jobs@acme.de.Send your …` → no email channel; a plain
     `jobs@acme.de. Send your …` → `jobs@acme.de`.
2. **Subresource redirects.** `route.continue_()` does not re-enter the route on redirect hops in
   the pinned Playwright, so the per-hop check does not run for them.
   - In autonomous sessions, **every** request goes through the hop-checked path. GET
     subresources (images, fonts, media, stylesheets, scripts) are fetched with
     `route.fetch(max_redirects=0)`.
   - Their 3xx responses are fulfilled so that the browser re-requests the next hop and the
     route checks it.
   - To bound memory: abort when `Content-Length` is over 10 MB, and abort responses without a
     `Content-Length` once the fetched body exceeds 10 MB. Media types (`media` resource type)
     are aborted outright; a form needs no video.
   - **Alternative, acceptable if simpler and verified:** block every redirect response for
     subresources in autonomous sessions. This means fetching with `max_redirects=0`, aborting
     on any 3xx for non-document resources, and letting documents follow the existing hop logic.
   - Test with real Chromium: an `<img>` whose URL redirects to a host on the block list is never
     requested at the second hop (the fixture server records hits).
3. **Inbox opt-out takes effect immediately.**
   - Re-read `inbox_enabled` (and `enabled`) from the database right before each model call and
     before each effect transaction.
   - When it is off, stop the batch: make no further model calls and apply no further effects.
     Pending mails stay `pending_model`.
   - Test: switching it off during a poll → no model call.

## Partials that touch hard rules

4. **German negation across the address** (3.1).
   - Evaluate negation on the clause text with addresses masked (replace each address with a
     placeholder token before matching), so that `nicht an jobs@acme.example senden` matches.
   - Add tests in German, English and Spanish with negation both before and around the address.
5. **Sender authentication provenance** (5.2).
   - Domain-only strong matches require `RADIUS_APPLY_IMAP_AUTHSERV_ID` to be configured.
   - They also require the `Authentication-Results` header with that exact authserv-id.
   - Without that configuration, domain-only matches are always weak (review only). Reply-chain
     matches stay strong.
   - DKIM alignment uses `header.d` only; there is no `header.i` fallback.
   - Update the docs: to get automatic stage changes from non-reply mail, set the provider's
     authserv-id (e.g. `mx.google.com`).
6. **DSN fields with folded or extra values** (5.4).
   - Unfold the headers first.
   - Any extra token, a second `<…>`, or trailing garbage in `Original-Message-ID` or
     `Final-Recipient` makes the field malformed, and the DSN has no effect.
   - Test the folded second ID.
7. **Rejected model quotes are not stored** (5.3). Only a quote that passed validation is
   persisted. Otherwise, store an empty quote and set `model_quote_invalid = true` (reuse an
   existing column or the effect-record JSON; no new column is needed if the JSON suffices).
8. **Confirmation region** (2.7).
   - Compute the diff only within the frame that held the form.
   - If the form element was detached, use the nearest surviving ancestor container, or the
     frame body when none survives.
   - Text from other frames is ignored.
9. **Browser exception text** (2.8). The tool bridge returns fixed error codes to the agent, never
   raw exception text.
10. **Legacy rows** (4.1). Treat a NULL `settings_version` as "older than current", so threshold
    edits reconsider them. (No such rows exist in production; this keeps the semantics simple.)

## Verification

Focused suite with and without `RADIUS_APPLY_BROWSER_TESTS=1`, the frontend build and
`alembic heads`, as in round 5.
