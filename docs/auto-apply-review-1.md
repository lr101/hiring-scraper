# Auto-apply v1: review round 1 (sol) and the fix plan

Reviewed commit d6af1a70. Each finding's decision is listed below. Line references point to
that commit.

## Fix (P0)

1. **Dry-run browser must never be able to submit.** Autonomous `dry_run` sessions abort *every*
   non-GET request (document, XHR, fetch, beacon, WebSocket upgrade, form post) for the whole
   session, with no click window. If a multi-step form needs a POST to advance, the dry run
   ends there and records `dry_run_done` with "stopped at step N (would need to post)".
   `navigator.sendBeacon` and service-worker registration are disabled in autonomous sessions
   (init script). Interactive sessions are unchanged.
2. **Live submit is one guarded click.** `submit_application` takes no free element. The session
   itself picks the final-submit control in the currently filled form (`is_final_submit` is true,
   the control is visible, and it is inside the same form/frame as the filled fields). Before
   clicking, the session checks that the page host is the reserved target host (or the same
   registrable domain / a known ATS host), that the page is not an account-creation or login
   page, and that no non-required consent boxes are ticked. It dispatches exactly one click with
   no retry fallback. Any exception or timeout after dispatch → `uncertain`.
3. **Re-authorise at the send boundary.** Inside the transaction that moves to `sending` (and in
   the form callback that authorises the submit), re-read the settings: `enabled` must be true,
   `mode == 'live'`, and the row's channel must be allowed. Recompute the channel and target
   and require them to equal the reservation (`channel`, `target`, `company_keys`); a mismatch
   returns the row to planning (state `skipped`, reason `target_changed`, no send attempted).
4. **Final check consistency.** Require a non-null, current `score_version` / non-stale match,
   as the planner does. Take `SELECT … FOR UPDATE` on the job's `job_applications` rows (all
   vacancy copies) and on the settings row inside the authorisation transaction, so a
   concurrent Journey save either commits first (and is seen) or waits. Journey writes and the
   sheet import take the same advisory lock key (`auto_apply_authorise`) briefly. Simple, and
   enough for a single-user app.
5. **Owner token and a lease for sending.** Add `claim_token` (uuid) and `sending_started_at`.
   All final writes condition on `claim_token`. Startup and periodic recovery mark only
   `sending` rows older than 30 minutes as `uncertain`. Form runners claim `ready` rows with
   `FOR UPDATE SKIP LOCKED` and set the token.
6. **Permanent send-attempt marker.** Add `send_attempted boolean not null default false`, set in
   the same commit as `sending`. Role dedupe and the unique partial index use
   `mode='live' AND (state <> 'skipped' OR send_attempted)`. "Skip" on an `uncertain` row is shown as
   "Didn't go out — allow again?". It needs an explicit confirmation and only then clears `send_attempted`.
   The default resolution of an uncertain row is "Mark as sent".
7. **Sheet role matching.** Store normalised `url_key`, `title_key` and `company_keys` on
   `external_applications` (indexed: btree on `url_key`, GIN on `company_keys`). Role dedupe
   compares the normalised job URL (and the job's apply URL from raw_metadata) with `url_key`, or
   an overlapping company key plus an equal normalised `title_key`. There is no SQL `ILIKE` prefilter on raw names
   and no result cap before the exact match.
8. **Egress.** In autonomous sessions, check every request (including redirect hops via
   `page.on('framenavigated')` and `request.redirected_from`) for public hosts and LinkedIn. A
   hit closes the session and sets `needs_manual` (reason `linkedin` or `private_host`).
   Service workers are blocked (`service_workers='block'` on the context). DNS-rebinding between
   check and connect is a known residual risk, the same as for interactive sessions; it is documented.
9. **API authentication: server-side live gate.** Radius endpoints have no app-level auth.
   Production runs behind an OIDC forward-auth proxy, and that stays unchanged. In addition,
   live mode requires the server env `RADIUS_AUTO_APPLY_LIVE=1`; without it, `PUT` with
   `mode='live'` returns 409 and the worker treats every row as dry-run. A caller who reaches an
   unprotected API therefore cannot cause real sends unless the operator has allowed them.
   Document this in docs/auto-apply.md, README and .env.example (Compose binds `0.0.0.0` by default).
10. **Application email evidence.** Use an address only when application-intent wording surrounds it
    within the same sentence or line: "Bewerbung(sunterlagen)? … (an|per E-Mail an|senden Sie)",
    "send your (application|CV|resume) to", "apply (by|via) e-?mail", "applications to".
    Reject addresses near contact/question wording ("Fragen", "Ansprechpartner", "questions",
    "contact", "Datenschutz", "privacy") unless application wording is also in that sentence.
    `raw_metadata.application_email` goes through the same check against the description. If
    neither the email nor the form channel is unambiguous, mark the row `needs_manual`.
11. **SMTP errors.** Persist only a category (`auth_failed`, `connect_failed`, `recipient_refused`,
    `sender_refused`, `data_error`, `timeout`, `other`) and the numeric SMTP code. Never store the
    server text.

## Fix (P1)

12. **Sheet import.**
    - A response with no header row, a missing title or company column, or 0 data rows when the
      last good set had more than 3 is a failure, and the last good set is kept.
    - Each import records `source_url` and a monotonically increasing `generation`. The lock is
      taken before the fetch, and the publish checks that the configured URL is unchanged.
    - Live sends require at least one successful import of the currently configured sheet URL,
      if one is configured.
13. **Journey sync.**
    - "Explicit decision" means: `auto_created is false`, or `previous_status is not null`, or
      status other than `new`.
    - The upsert is an `INSERT … ON CONFLICT DO UPDATE … WHERE` that applies this rule atomically.
    - Momentum events from the sheet carry `source='sheet'` plus the row key (a new nullable
      column on `application_momentum_events`, or a separate table) and are counted once per
      sheet row key, whether or not the row is matched now.
14. **Company block after a terminal stage.** A `sent` ledger row blocks the company only while
    the current Journey stage of that job (its vacancy group) is active. Role dedupe stays permanent.
15. **Planner fairness.**
    - Use a rotating keyset cursor over the score band, kept in the settings row. Candidates
      rejected for transient reasons (company blocked, daily limit) are not persisted.
    - A `dry_run_done` or `skipped` row is reconsidered when the job's score or
      `source_content_hash` changed since the row was created (store both on the row).
16. **Stale documents.** At authorisation, recompute the documents' input digest, revisions,
    language and render id. Any mismatch → back to `preparing`.
17. **Form success detection.**
    - `sent` requires a navigation or DOM change after the click whose text contains
      application-confirmation wording, and that text must not have been present before the click.
    - Otherwise the row is `uncertain`.
18. **Frontend activity filter.** Fetch the settings once on mount. The list fetch is keyed on
    `(filter, page)` and uses an AbortController. Unsaved settings fields are not reset by list reloads.

## Fix (P2)

19. Normalise header inputs: collapse whitespace and newlines and cap the subject at 200
    characters. Build the message inside the row's try block, and mark construction errors
    `failed` on that row.
20. Commit the defer/skip before raising the refusal back to the browser.
