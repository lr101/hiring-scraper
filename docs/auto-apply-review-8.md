# Auto-apply: review round 8 (sol re-check of round 7 at 8c0744c5) and the fix plan

The default configuration is a go. These fixes are what each live mode still needs. Every fix fails closed.

## Inbox

1. **A retry's evidence must point at the stored target.**
   - On a model retry, the freshly recomputed match must identify the *same* target as the stored row (the same ledger row, job or sheet row).
   - If it identifies a different target, or none, the mail goes to review only (`needs_review_reason='match_changed'`) and no model call is made.
   - Test: a unique authenticated match that moves from application A to B leaves A unchanged.
2. **Returned DSN parts are decoded before they are validated.**
   - Decode the returned original-headers part with its Content-Transfer-Encoding (base64 or quoted-printable) before parsing it with `compat32`.
   - If decoding fails, or the part can't be parsed, the report is malformed and has no effect.
   - Test: a base64 `message/global` part carrying a folded second Message-ID → no bounce.
3. **Every parent of a reply is checked.**
   - Parse *all* IDs in `In-Reply-To` as well as in `References`.
   - If the IDs from both headers map to more than one ledger row, the reply is a conflict and goes to review.
   - Test: an `In-Reply-To` with two IDs that match two applications → review.

## Live email

4. **Only the message data is sent after authorisation.**
   - Before the authorising transaction:
     - serialise the message to bytes (`message.as_bytes(policy=SMTP)`);
     - connect, run EHLO/STARTTLS and log in;
     - run `MAIL FROM` and `RCPT TO` with the low-level `smtplib` calls (`server.mail`, `server.rcpt`) and check their reply codes;
     - send `NOOP` right before the commit so a dropped idle connection is caught.
   - Any failure up to this point is a normal pre-authorisation retry; `send_attempted` is not set.
   - After the `sending` commit, the only network call is `server.data(bytes)`.
   - Track a local `data_started` flag. If an exception happens after the commit but before `data()` was called, that is a proven failure before DATA: return the row to `ready` with `send_attempted` cleared, in a write fenced by the claim token.
   - Once `data()` has been called, any error → `uncertain`.
   - If the database wait between `RCPT` and the commit takes longer than 30 s, abort the attempt: `RSET`, close the connection, and retry later.
   - Tests cover each branch, with smtplib mocked.

## Live forms

5. **Submissions sent as a plain GET.**
   - In every autonomous session, an init script intercepts the `submit` event of forms whose method is GET, plus `form.submit()` / `requestSubmit()` calls on them.
   - In dry-run or `no_post` mode, the script calls `preventDefault` and records "would submit (GET form)". The dry run then ends as `dry_run_done`.
   - In live mode, a GET-form submission counts as an application-bearing request: it goes through the same pre-submit eligibility re-check, and it is counted toward the session outcome as if it were a non-GET request.
   - Test, in real Chromium: a dry-run GET form is never sent to the server; the fixture server records no hit with the query.
6. **Eligibility before the first request that can submit.**
   - A live session starts with posting held (`no_post`), even though it is authorised.
   - The first non-GET request (or GET-form submission) pauses in the route handler. The handler runs the pre-submit eligibility re-check: a short transaction in E1 lock order, on a worker thread with a 10 s timeout.
   - If the check passes, posting is allowed for that session and the request continues. If it fails or times out, abort, end the session as `needs_manual` with reason `eligibility_changed`, and leave `send_attempted` as it was.
   - The pre-click re-check before the final submit stays as it is.
   - Test: a background autosave POST is held until the check runs, and is refused once the score has risen above `manual_score`.
