# Auto-apply: review round 5 (sol's final re-check at 122ebe34) and the fix plan

## Verdict

- **Default configuration** (disabled, dry-run, no server gate): safe from outbound
  applications.
- **Live mode:** not yet safe.
- **The form channel is still the main risk.** Remaining issues there: redirect semantics through
  `route.fetch`, cross-host posts, WebSocket accounting, and eligibility drifting during a
  minutes-long session.
- **The email channel is close to safe.**

The plan below fixes these issues. It also stages the rollout so email can go live before forms.

## 1. Rollout gates

1. **Separate gates per channel.**
   - `RADIUS_AUTO_APPLY_LIVE=1` enables live **email** only.
   - Live **form** submissions additionally need `RADIUS_AUTO_APPLY_LIVE_FORMS=1`, documented
     as experimental.
   - Without the forms gate, form rows always run as dry-run, even in live mode, and the UI says so.
2. **The inbox has its own switch.**
   - Add `inbox_enabled` (default **false**) to the settings, editable in the UI.
   - The worker polls IMAP and calls the model only when it is on, whatever the IMAP env vars say.
   - `RADIUS_APPLY_IMAP_*` being configured alone does nothing.

## 2. Form channel

1. **Egress in live sessions.**
   - Any non-GET request (and any request with a body) may go only to the reserved destination.
     That means the exact reserved host, or its registrable domain when it is not a
     multi-tenant ATS.
   - Other non-GET requests are aborted, analytics included.
2. **Redirects.**
   - Don't rewrite redirects for requests that carry credentials or a body.
   - A cross-origin 3xx on a non-GET request, or on a request with a body, is aborted and ends
     the session (`needs_manual`, or `uncertain` if a non-GET already left).
   - Same-origin redirects and GET navigations keep the `route.fetch(max_redirects=0)` hop check.
3. **Responses are not buffered.**
   - Downloads are disabled (`accept_downloads=False`).
   - Use `route.fetch` only for document, XHR and fetch requests, and abort any response whose
     `Content-Length` is over 10 MB.
   - Let images, fonts, media and stylesheets continue without fetch (GET only).
4. **WebSockets are blocked in every autonomous session, live included.** A portal that needs
   WebSockets ends the session as `needs_manual`.
5. **An uncertain send blocks the company.**
   - A ledger row in `uncertain`, or in `needs_manual` with `send_attempted`, blocks its company
     until the applicant resolves it. It already blocks the role.
   - The zero-request rule clears `send_attempted` only if no non-GET request and no WebSocket
     ever left.
6. **Re-check eligibility right before submitting.**
   - Immediately before the guarded submit click, run a short transaction in the E1 lock order.
     Check settings and the live gate, the score band (including `manual_score`), role and
     company dedupe, and the claim token.
   - If the check fails, don't click. The outcome is `needs_manual` with reason
     `eligibility_changed`. `send_attempted` stays set if any non-GET already left
     (uploads count).
   - Update the residual-risk text in `docs/auto-apply.md` to match.
7. **Confirmation.**
   - Identify the confirmation region: the element replacing the form, or the new content in the
     form's frame. Within it, require application-specific wording (application or Bewerbung or
     candidatura, together with a success verb).
   - Reject when the same region contains error or negation wording ("unsuccessful",
     "nicht erfolgreich", "could not", "konnte nicht", "error", "Fehler", "failed",
     "fehlgeschlagen") or a document-only success ("Document successfully submitted").
   - Otherwise the outcome is `uncertain`.
8. **Diagnostics.** Guard messages and browser exceptions log a fixed reason code only: no page
   text, no exception text.

## 3. Email channel

1. **Negated application clauses don't count.**
   - "Do not send", "nicht an … senden", "keine Bewerbungen an", "no envíes" in the same clause
     reject that address.
   - Clause splitting also breaks on punctuation that isn't followed by whitespace.

## 4. Planner and sheet

1. **Settings versions.**
   - Store `settings_version` (bumped on every settings save) on each planned row.
   - A changed `manual_score`, `min_score` or `channels` makes `skipped` and `dry_run_done` rows
     eligible for reconsideration.
2. **Stale sheet fetches never publish.**
   - Read the sheet `generation` before fetching.
   - Publish only if the generation under the publish lock still equals it. Otherwise discard
     the result.
3. **Ready-row selection takes the advisory lock first (E1).** Fingerprint re-association in the
   inbox locks and re-reads the email row first.

## 5. Inbox

1. **Model gate veto.**
   - Keep the rule classifier's guarded spans (conditional, negated, process).
   - If the model's evidence quote overlaps a guarded span, or the rules downgraded that sentence
     to acknowledgement, apply no automatic effect: send it to review.
   - Validate the quote against exactly the authored slice sent to the model, with whitespace
     normalisation only.
2. **Sender authentication for domain-only matches.**
   - A strong match by sender domain also needs the topmost `Authentication-Results` header,
     added by the receiving provider, to show `dmarc=pass` for the From domain. As a fallback it
     needs `dkim=pass` with `header.d` aligned to the From domain.
   - Optionally, `RADIUS_APPLY_IMAP_AUTHSERV_ID` pins the authserv-id.
   - Without that evidence the match is weak and goes to review.
   - Reply-chain matching compares Message-IDs exactly; IDs are case-sensitive.
3. **Snippets and quotes come only from authored, quote-stripped text.** Stop extraction at an
   Outlook reply boundary (`OutlookMessageHeader`, `divRplyFwdMsg`, or a
   "From:/Von:" + "Sent:/Gesendet:" header block) and drop everything after it, including
   sibling nodes.
4. **Stricter DSN parsing.**
   - `Original-Message-ID` must be exactly one `<…>` token.
   - `Final-Recipient` must be `rfc822;` followed by one addr-spec, with balanced angle brackets
     if any.
   - Anything else is malformed and has no effect. Malformed values are fingerprinted as-is.
5. A complete literal of exactly 5 MiB is accepted.
6. Calendar parsing evaluates each VEVENT on its own, and the body `METHOD` wins over the MIME
   parameter when they disagree.
7. The folder name and the DSN original ID go through the sanitiser.
8. **Frontend.**
   - When a mutation completes, refresh the *current* tab and offset.
   - When the rules and the model disagree, show both kinds as separate choices. The chosen kind
     is sent to the preview and the mutation.

## 6. Test suite

- In the full `scripts/ci/check.sh` run, `test_browser.RealChromiumLifecycleTests` found 6
  Chromium processes still running at its start. It passes on its own and together with the
  auto-apply tests.
- Find which test leaves Chromium descendants running: run `unittest discover` in halves, or
  look for browser sessions or pools opened by the new tests without cleanup. Fix the leak at
  its cause. If it is pre-existing and unrelated, prove that and report it.
