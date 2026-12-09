# Auto-apply review round 9: decided fixes

sol re-checked `c398b4ea`. The default configuration is GO. Live email, live forms and the
inbox are still NO-GO. Each item below is decided; implement it as written. Every fix
needs a test that fails without it.

## Inbox

1. **R8-1: re-check a retry immediately before its model call.**
   Under the inbox lock, right before each retry's model call, recompute the match and
   build the prompt from that fresh result. If the target differs from the stored target,
   or the job/application is no longer open, set `match_changed` and skip the call.
   Keep the existing re-check in `apply_model_verdict`.
2. **R8-2a: decode the original MIME body bytes.** For a returned DSN part, take the raw
   body bytes from the original message source (the bytes between the part's header block
   and its boundary). Never re-serialise an already-parsed part. Decode those bytes by
   their CTE, then parse.
3. **R8-2b: strictly validate returned headers.**
   - Exactly zero or one `Content-Transfer-Encoding` header, with a non-empty, known value
     (case-insensitive, whitespace-trimmed). Anything else makes the report malformed.
   - After parsing the inner headers, any `compat32` header defect (for example
     `MissingHeaderBodySeparatorDefect` or `InvalidHeaderDefect`) makes the report malformed.
   - Exactly one Message-ID in the returned headers; two or more makes it malformed.
4. **R8-3: ignore IDs inside comments.** Parse `In-Reply-To` and `References` with a
   tokenizer that removes RFC 5322 comments (nested parentheses, quoted pairs) and
   quoted strings before extracting `<msg-id>` tokens. Only tokens outside comments count.

## Live email

5. **R8-4a: apply the RCPT deadline to the database wait.** Compute the deadline when
   RCPT succeeds. On the authorising transaction, set `lock_timeout` and
   `statement_timeout` to the remaining time; if it is under 1 s, do not start the
   transaction. Give NOOP its own socket timeout bounded by the remaining time. On any
   timeout, roll back, then send RSET and close the SMTP connection (best effort), then
   record a retry with `send_attempted` unchanged (false).
6. **R8-4b: cover the commit with the pre-DATA handler.** Put the commit/transaction
   exit inside the region where `data_started` is false. If an exception occurs there
   (for example a lost commit acknowledgement), close SMTP without DATA. Then, in a new
   transaction, set the row back to `ready` with `send_attempted=false` **only if** the
   row is `sending` and its `claim_token` matches ours. If the update matches nothing,
   the commit never happened, and the existing retry path applies.

## Live forms

7. **R8-5a: native effective-method semantics, capture phase.**
   - The submit listener runs on `window` in the **capture** phase. Use `form.method`,
     the IDL attribute, which normalises whitespace/case and falls back to GET. For the
     submitter, use `submitter.formMethod` only when the submitter has the `formmethod`
     attribute **and** the IDL value is non-empty.
   - The helper is now only an optimisation; item 8 is the guarantee.
8. **R8-5b: enforce GET restrictions at the network boundary (the guarantee).**
   - In `_route`, classify every **main-frame navigation** request (resource type
     `document`, frame is the main frame) to the reserved destination host, after the
     initial page load, whose URL has a non-empty query string, as *possibly submitting*.
   - Dry-run / `no_post`: abort it and end the session `dry_run_done` with
     "would submit (GET navigation)".
   - Live: treat it exactly like the first non-GET request: the eligibility hold (E1,
     10 s), `non_get_requests += 1`, sensitive fetch handling.
   - The page-visible binding can no longer make a request less restricted. It can only
     add an earlier dry-run stop.
   - A portal that needs query-string navigations before the real submission therefore
     ends `needs_manual` in live, or `dry_run_done` early. That is accepted.
9. **R8-6: keep `send_attempted` after a first-request rejection.** When the
   eligibility hold rejects the first submitting request in a live session that was
   authorised (`send_attempted` committed true), finalise as `needs_manual`
   (`eligibility_changed`) and **keep** `send_attempted=true`. Carry an explicit
   `first_request_rejected` result from the session into `execute_form_application`; do
   not infer it from `non_get_requests == 0`. Update the score-rise test's assertion.

## Docs

Update `docs/auto-apply.md` / `docs/auto-apply-inbox.md` with the final behaviour, and add
a short CHANGELOG line.
