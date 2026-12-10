# Auto-apply inbox (phase 2): review round 2 (sol) and the fix plan

Reviewed commit ad7c0d08. Every item below has a decided fix. Schema changes go in a new
migration after the round-1 migration (0056); this one is 0057.

## P0

1. **IMAP errors are categories only.** Store, log and return only `connect_failed`,
   `tls_failed`, `auth_failed`, `folder_missing`, `protocol_error`, `timeout`, `parse_error` or
   `other`. Never include exception text or server responses, and never use `str(exc)`. Keep
   the existing literal scrubber as a second layer.
2. **Bounces must be exact, and sends stay counted.**
   - Treat a mail as `bounce` only when all of these hold:
     - it is a DSN (`multipart/report; report-type=delivery-status`);
     - a per-recipient block has `Action: failed` and a `Status: 5.x.x`;
     - the original Message-ID (from the `text/rfc822-headers` / `message/rfc822` part's headers, or `Original-Message-ID`) equals a ledger row's stored Message-ID;
     - the `Final-Recipient` equals that row's target address (case-insensitive).
   - `Action: delayed`/`relayed`/`delivered`, or 4.x.x statuses, are kind `delivery_delay`, with no effect.
   - A bounce never reduces the daily-limit count: the daily limit counts rows with
     `send_attempted` by their send time, whatever their state.
3. **Private mailbox data in API responses.**
   - Every response carrying mailbox data (inbox, activity timelines, focus alerts, sheet suggestions) sends `Cache-Control: no-store`.
   - Do not change the Compose bind default; production runs behind the OIDC forward-auth proxy. Instead, add a prominent note to README / .env.example: set `APP_BIND=127.0.0.1` unless the API sits behind an authenticating proxy, because Radius has no built-in login and auto-apply exposes mailbox content and send controls.
   - Snippets older than 180 days are cleared (set to an empty string; metadata kept) by the existing bounded cleanup in `app/cleanup.py`.
4. **No content from attachments or forwarded messages.**
   - The text walk skips the whole subtree of any part that is an attachment, `message/rfc822`, `message/global`, `text/rfc822-headers`, or `multipart/report`'s non-first parts.
   - For DSNs, extract only the allowlisted fields above: Action, Status, Final-Recipient and the original Message-ID.
   - The snippet is built only from the top-level body's first text part.

## P1

5. **Matching tiers. Automatic effects only on strong identity:**
   - **Strong:** `In-Reply-To` (preferred) or `References` equals exactly one live ledger row's
     Message-ID. If the references point at several different rows, the match is a conflict and goes to review.
   - **Strong:** the sender's registrable domain equals the reservation target address's domain, or the job/application
     URL's registrable domain, **and** that domain is not generic (gmail, googlemail, outlook, hotmail, live, yahoo, gmx, web.de,
     t-online, icloud, proton, aol, mail.com) and not a shared ATS. In addition, exactly one active application exists at that company.
   - **Weak (review only, never automatic effects):** shared ATS senders, company-name-only and title tie-break matches.
     They are stored as a suggestion, and the user confirms.
   - **No effects ever:**
     - mail From the application address itself;
     - mail with `Auto-Submitted` other than `no` (except a DSN handled by item 2);
     - `X-Autoreply`, `X-Autorespond`, `Precedence: bulk|list|junk`, or a `List-Id` / `List-Unsubscribe` header;
     - subjects matching out-of-office patterns (Abwesenheit, Out of office, Automatic reply, Fuera de la oficina).
     These mails are classified `other` with confidence 0.3.
6. **Classifying current, affirmative text.**
   - Strip quoted history before classifying:
     - lines starting with `>`;
     - everything after `On … wrote:`, `Am … schrieb …:`, `El … escribió:`, `-----Original Message-----`, `----- Ursprüngliche Nachricht -----`, or a `Von:`/`From:` + `Gesendet:`/`Sent:` header block.
   - `interview` needs an affirmative invitation addressed to the applicant, for example: "(would like|we'd like|pleased) to invite you", "invite you to an? (interview|call|conversation)", "(möchten|würden) (Sie|dich) … (einladen|kennenlernen)", "laden (Sie|dich) … ein", "nos gustaría invitarte|invitarle", or a calendar `METHOD:REQUEST` invite. A booking link only counts when it appears together with such wording.
   - These turn an interview match into an acknowledgement:
     - conditional or generic phrases: "selected candidates", "ausgewählte Kandidat", "if your profile", "sollte(n)? … passen", "falls", "in the event";
     - negations within 6 words: "unable", "not", "nicht", "kein", "no podemos".
   - `METHOD:CANCEL` → `other`.
   - The same conditional and negation guards apply to `offer`.
7. **Stage writes are serialised with Journey and re-read.**
   - Take the same lock that Journey's `set_job_application` takes for that job (follow journey.py), then re-read the canonical stage under it.
   - Automatic `interview` applies only from `waiting_for_reply` or `automated_application`. Automatic `rejected` also applies only from those two stages.
8. **Undo is exact.**
   - Persist an effect record on the email row: the affected `job_applications.id`, its prior `status`/`previous_status`, the `updated_at` we wrote, the inserted momentum event id, and any ledger row id with its prior state.
   - Undo first checks that the current row still has our `updated_at` and status. If not, it refuses with "changed since", leaves things untouched, and tells the user.
   - It deletes the momentum event by id only.
   - It never restores a ledger state of `sending`; a restored bounce goes back to the ledger's prior terminal state.
   - It suppresses the focus alert.
9. **Sheet sync never moves a stage backwards.**
   - Define a stage rank: new < open/in_gots_hand < waiting_for_reply/automated_application < interview < accepted. `rejected`, `closed` and `not_interested` are terminal.
   - The sheet sync may only raise the rank, or set terminal states from a terminal sheet status. It never lowers an inbox- or user-set stage. Round-1's explicit-decision rule still applies.
10. **Assignment takes one target.**
    - The API takes exactly one of `auto_application_id`, `job_id` or `external_application_id` (422 otherwise) and derives the linked ids server-side.
    - Applying a classification with confidence below 0.85, or from a weak match, requires `confirm: true`. The UI shows a confirm step ("This will move X to Interview").
11. **Frontend.** Status and counts refresh separately from the editable settings form. Inbox actions never reset unsaved fields; the round-1 item 18 structure applies.

## P2

12. **Cursor.**
    - Persist `folder`, `uidvalidity` and `last_uid` together, and only on success. A different folder or uidvalidity means a fresh state.
    - Advance `last_uid` only through UIDs that were processed or quarantined: stop at the first transient fetch failure.
    - Permanent parse failures are stored as a quarantine row (kind `unparseable`, no content) so the cursor can pass them.
13. **Bounds.**
    - At most 50 messages per cycle and a 60 s cycle budget.
    - Fetch `RFC822.SIZE` first; a message over 5 MB is quarantined as `too_large`, kept with metadata only, and goes to review.
    - At most 200 MIME parts per message.
    - An unparseable or overflowing Date header falls back to the IMAP INTERNALDATE, or to now.
    - One bad message never aborts the batch.
14. **Delivery key versus dedupe.**
    - Unique key `(folder, uidvalidity, uid)`.
    - `message_id` gets a plain index instead of a unique one.
    - Add a `fingerprint` (sha256 of normalised From, Date, Subject and the first 2 KB of text), unique, for rescans after a UIDVALIDITY change.
    - The same Message-ID with a different fingerprint is stored and flagged `needs_review`.
