# Auto-apply review round 10: decided fixes

sol re-checked `5752b004`. The default configuration is GO. Live email, live forms and the
inbox are still NO-GO. Each item below is decided; implement it as written. Every fix
needs a test that fails without it (a real-Chromium or PostgreSQL test where the finding
came from one).

## Live email

1. **R9-E1: one deadline for the whole authorising transaction.**
   - Production runs PostgreSQL 17 (`docker/Dockerfile.postgres`), so use
     `SET LOCAL transaction_timeout` as the first statement, set to the time remaining
     until the RCPT deadline (rounded down, in ms). Keep `lock_timeout` and
     `statement_timeout` at the same value as a secondary bound.
   - Re-check the wall clock after commit, before DATA. If the deadline has passed, do
     not call DATA. Treat it exactly like a pre-DATA failure: close SMTP, then make the
     claim-fenced revert to `ready` with `send_attempted=false`.
   - Map `transaction_timeout` errors (SQLSTATE `25P04`) like `55P03`/`57014`.
2. **R9-E2: move NOOP out of the lock and bound it absolutely.**
   - Run NOOP **before** opening the authorising transaction, not under the lock.
   - Bound it absolutely: set the socket timeout to the remaining time, and after it
     returns, check `monotonic() <= deadline`. If the check fails, the result is a timeout.
   - Classify `socket.timeout`/`TimeoutError`, and `SMTPServerDisconnected` whose
     `__context__`/`__cause__` is a timeout, as `timeout` (RSET best effort, close, retry
     with `send_attempted=false`).

## Live forms

3. **R9-F1: classify before the destination check; gate every redirect hop.**
   - In `_route`, decide "possibly submitting" first, for any host. That covers non-GET
     requests, GET-form submissions, and main-frame document navigations with a query
     string after the initial load.
   - Then apply the reserved-destination check. A possibly submitting request to any host
     other than the reserved destination is aborted. In dry-run the session ends
     `dry_run_done` ("would submit (GET navigation)"). In live it ends `needs_manual`
     (`off_destination_submit`), and the request is never sent.
   - When the route handler follows redirects itself (`max_redirects=0` hop loop), run
     the same classification and gates on **each hop** before fetching it.
4. **R9-F2: one submission allowance per live session.**
   - Keep a session flag `submission_consumed`. The first possibly submitting request
     that passes the eligibility hold consumes it **before** it is forwarded.
   - Any later possibly submitting request (a reload, a replay, a redirect hop to a
     query URL, a second POST) is aborted, and the session ends `uncertain` if the first
     one may have reached the server, else `needs_manual`.
   - Exception: non-GET requests to the reserved destination before the submission
     (autosave) already pass through the hold. Treat **the first** of them as the
     consumed submission too. There is still exactly one forwarded possibly submitting
     request per session.
   - Accept that portals that need several requests become `needs_manual`/`uncertain`.
     Document this.
5. **R9-F3: canonical URL comparison.** For the initial-load / redirect-chain exemption,
   compare canonical network URLs: strip the fragment, normalise the scheme/host case and
   default ports.
6. **R9-F4: only the route hold sets `first_request_rejected`.** Remove every other
   assignment. A pre-click refusal (no click, no request) returns
   `first_request_rejected=False` and follows the existing zero-request path.

## Inbox

7. **R9-I1: exactly one Message-ID whenever a returned part exists.** If the DSN
   contains a returned original part (`message/rfc822`, `text/rfc822-headers`,
   `message/global`, `message/global-headers`), it must yield exactly one Message-ID.
   Otherwise the report is malformed. Never fall back to the delivery-status
   `Original-Message-ID` when a returned part is present.
8. **R9-I2: require the closing delimiter.** The raw splitter must find the closing
   `--boundary--` delimiter of the report multipart, and of any nested multipart it
   descends into. Any `CloseBoundaryNotFoundDefect` (or other multipart defect) on the
   parsed message also makes the report malformed: no automatic effect.
9. **R9-I3: tokenise the raw header values.** Read `In-Reply-To` and `References` from
   the raw header bytes/strings (`compat32`, undecoded; no RFC 2047 decoding) before
   stripping comments and extracting `<msg-id>` tokens. Decoded values may still be used
   for display only.

## Docs

Update `docs/auto-apply.md` / `docs/auto-apply-inbox.md` with the final behaviour
(including the one-submission-per-session rule), and add a short CHANGELOG line.
