# Auto-apply phase 2: application inbox (spec)

The application mailbox also receives employer replies. Radius reads it and keeps
application stages current without the applicant opening every email.

**The inbox has its own switch.** `inbox_enabled` in the auto-apply settings (Settings →
Auto-apply → *Read employer replies*) defaults to **off**. Only when it is on does the worker
connect to IMAP and call the model. Configured `RADIUS_APPLY_IMAP_*` variables alone do
nothing: `poll_inbox_once` returns `{enabled: false, fetched: 0}` without opening a connection,
and no pending model check runs.

**Switching it off takes effect immediately.** A running poll re-reads `inbox_enabled` from the
database right before every model call and inside every transaction that may apply an effect
(storing a mail, applying a model result). Once it is off, the batch stops: no further model
call and no further effect. Mails already stored stay `pending_model`, and messages not yet stored
are read again by a later poll (the cursor advances only past stored ones). **Accepted residual:**
a switch-off committed while one model call is already in flight takes effect as soon as that call
returns; the verdict from that in-flight call is discarded unapplied so no effect is written, and
no further calls in the batch run.

## Mailbox access, cursor, bounds, and error safety

IMAP over TLS, from environment variables only: `RADIUS_APPLY_IMAP_HOST`,
`RADIUS_APPLY_IMAP_PORT` (default 993; 143 uses STARTTLS), `RADIUS_APPLY_IMAP_USER` and
`RADIUS_APPLY_IMAP_PASSWORD` / `_PASSWORD_FILE` (each defaults to the SMTP value),
`RADIUS_APPLY_IMAP_FOLDER` (default `INBOX`; control characters are removed),
`RADIUS_APPLY_IMAP_AUTHSERV_ID` (your provider's authserv-id, e.g. `mx.google.com`; **required for
automatic stage changes from mail that is not a reply**, see sender authentication).
`RADIUS_APPLY_ADDRESS_ALIASES` (comma-separated)
lists further addresses that deliver into the application mailbox; together with
`RADIUS_APPLY_FROM` and the IMAP/SMTP users they count as the applicant's own addresses (own
`From` detection and calendar attendees). Read-only: `EXAMINE`, `RFC822.SIZE`,
`INTERNALDATE`, `BODY.PEEK[HEADER.FIELDS ...]`, and a partial `BODY.PEEK[]<0.5242880>` only,
so mails stay unread for the applicant. Nothing is ever deleted, moved, flagged, or answered.

* **Error categories only:** IMAP failures are stored (`last_error`), logged, and returned
  solely as closed categories: `connect_failed`, `tls_failed`, `auth_failed`,
  `folder_missing`, `protocol_error`, `timeout`, `parse_error`, `db` (round 29/30: a database
  error that is not specific to the message stopped ingestion), or `other`. Raw exception
  text and server responses are never stored or returned; a literal credential scrubber
  remains as a second layer.
* **One poll at a time (round 27):** before it reads the cursor, a poll takes the session-level
  `pg_try_advisory_lock(85793011, 15)`. It holds that lock through IMAP I/O, ingestion, the cursor
  commit and the model checks (model retries included), then releases it. When another poll holds
  it, the new poll does nothing at all and returns `skipped = 'poll_busy'`: no cursor read, no IMAP
  contact, no error recorded.
* **Poll lock connection (round 28):** the lock is taken on a dedicated autocommit connection of
  its own engine (`NullPool`, the same DSN), never on a connection from the app session pool, so
  no pooled connection can be handed back to the app still holding the lock. The connection is
  closed right after the unlock, which ends its database session; if the unlock fails, closing it
  releases the lock all the same.
* **IMAP account (round 28):** the cursor and stored mail are scoped to
  `account_id = sha256(lower(host) + ':' + port + ':' + lower(username))`, first 32 hex
  characters. Only this hash is stored; the username is never stored, logged or returned (neither
  is the hash: the status API does not expose it).
* **One cursor per account (round 29):** `auto_apply_inbox_state` has one row per IMAP account,
  keyed by `account_id`, each with its own folder, `UIDVALIDITY`, `last_uid`, boundary,
  `rescan_since`, `initial_scan`, poll times and `last_error`. A poll reads and writes only the
  configured account's row. An account seen for the first time gets a fresh row and follows the
  first-scan rules below, even if its server reports the same `UIDVALIDITY` and UIDs as another
  account. Switching back to an account resumes its stored cursor; if that account's
  `UIDVALIDITY` or folder changed meanwhile, the generation-change rules apply (a rescan boundary;
  rows below it that do not merge are review-only). The settings/status API shows the active
  account's row only.
* **Cursor (`auto_apply_inbox_state`):** persists `(folder, uidvalidity, last_uid)` of its account
  together, plus `rescan_boundary_uid`, `rescan_since` and `initial_scan` while a scan up to a
  boundary is pending (see below). As soon as a poll has the generation and its boundary, and
  before it searches or fetches any message, it commits the folder, `UIDVALIDITY`,
  `rescan_boundary_uid`, `rescan_since`, `initial_scan` and a resume UID of 0 in a short
  transaction of its own (round 27), only if the cursor still has the value read at the start;
  otherwise the poll stops before fetching and keeps the newer cursor. A retry of that scan reuses the stored boundary and date and
  never recomputes them, so mail delivered after detection stays beyond the boundary.
  A server that reports no `UIDVALIDITY` fails the poll (`protocol_error`) and leaves the
  cursor alone. The poll reads the cursor at the start and writes it back only if it is still
  that value, so an overlapping poll can never move it backwards; a failed poll only records
  `last_attempt_at` and the error category (chunks it committed before failing keep the cursor
  they advanced). A different `folder` or `uidvalidity` of the account starts a fresh state with
  a boundary and a 30-day `SINCE` scan up to it.
* **Searches (round 28):** while `last_uid` is below the boundary, a poll searches
  `UID 1:<boundary> SINCE <rescan_since>` for the part up to the boundary and
  `UID <max(boundary, last_uid) + 1>:*` with **no** date filter for everything after it. The two
  results are joined, sorted by UID and paged (50 per poll). Mail delivered after detection is
  therefore always read, even when its `INTERNALDATE` is old (for example a message moved into the
  folder). Without a pending boundary a poll searches `UID <last_uid + 1>:*`. The `SINCE` date
  (`rescan_since`) is fixed when the scan starts and reused by every poll until the boundary is
  cleared, so a retry after midnight still searches the oldest day. `last_uid` advances only past
  committed rows, quarantines and verified duplicates: polling stops at the first transient fetch
  or persistence failure so that UID is retried on the next cycle.
* **Every early stop is partial (round 28):** each early exit of the fetch loop, the deadline
  included (after the search, after a message's metadata, or anywhere before the whole page is
  read), records `partial_error` (`timeout` for the deadline). Such a poll is never complete: it
  advances `last_uid` only through stored messages, keeps a pending boundary and its `SINCE`
  date, and records the category in `last_error`.
* **Bounds:** at most **50 messages** per cycle, and one **60 s** deadline for the whole poll.
  The deadline is checked before every IMAP command, so before every body fetch (round 30: never
  between a completed body fetch and its storage), and
  the socket timeout is set to the remaining budget (at least 5 s). `RFC822.SIZE` and
  `INTERNALDATE` are fetched before the body. A message over **5 MiB** (5,242,880 bytes) is
  quarantined as `too_large`, and one without a size as `size_unknown`, both with header
  metadata only. The body is a partial fetch capped at 5 MiB; a complete literal of exactly
  5 MiB is accepted, and a literal shorter than `RFC822.SIZE` is quarantined as `truncated`. MIME
  parsing walks at most **200 parts** per message. Unparseable or overflowing `Date` headers
  fall back to the IMAP `INTERNALDATE`, or to `now`. One bad message never aborts the batch.
* **Persistence while fetching (round 29, round 30):** fetched messages are not held until the
  fetch loop ends. Each fetched message is handed over in UID order, stored and committed, and the
  cursor advances to its UID, before the next body is fetched (a chunk size of 1); a failure stops
  before the failed UID. A body whose fetch completed is always stored, even when the deadline
  passed during its fetch: storing one message is bounded and short. So a slow mailbox still makes
  progress on every poll (for example 7 s per body with the 60 s budget stores nine messages per
  poll), a failure loses nothing already fetched, and the next poll resumes from the committed
  cursor. A poll that stops early this way neither covers the boundary nor re-reads model retries.
* **Persistence:** each message is stored in its own short transaction and savepoint. A
  duplicate key is a verified duplicate. Round 30: only a **message-specific** database error, a
  `DataError` (SQLSTATE class `22`) or a non-duplicate `IntegrityError` (class `23`), stores a
  content-free `unparseable` quarantine row, so one message that can never be stored does not
  block the inbox. **Every other** database error (connection `08`, transaction rollback `40`,
  insufficient resources `53` such as disk full `53100`, object state `55`, operator intervention
  `57`, system `58`, internal `XX`, or an unknown error) is not the message's fault and is never
  quarantined: the poll stops before that UID with `partial_error = 'db'` and the next poll reads
  the message again. Only the error type is logged, never SQL parameters. NUL and other control characters (except
  newline and tab) are removed from every stored string.

## Stored message (`application_emails`), dedupe, and privacy

Columns include `id, account_id, folder, uidvalidity, uid, raw_sha256, message_id, in_reply_to,
references (text[]), from_address, from_domain, subject, received_at, snippet, kind,
confidence, match_strength, needs_review_reason, auto_application_id, job_id,
external_application_id, applied, previous_stage, effect_record (jsonb), focus_suppressed,
ignored, resolved_by, model_status, model_attempts, model_next_attempt_at, model_kind,
model_confidence, evidence_quote, model_quote_invalid, dsn_original_message_id, dsn_failed_recipients, created_at,
updated_at`.

* **Identity and dedupe (round 25):**
  - **Within one mailbox generation** (the same account, folder and `UIDVALIDITY`) the UID is the
    identity: a unique partial index on `(account_id, folder, uidvalidity, uid)`
    (`NULLS NOT DISTINCT`; round 28 added `account_id`). A rescan of a stored UID is a duplicate;
    the same folder, `UIDVALIDITY` and UID in another IMAP account is another delivery. There is no content-based merging: two deliveries with
    different UIDs are always two rows, even with identical bytes.
  - **Rescan boundary (round 26):** when a poll finds that the saved generation changed (a new
    `UIDVALIDITY` or folder), it records `rescan_boundary_uid` on the cursor: the highest UID that
    existed at detection time, `UIDNEXT - 1` from the `EXAMINE` response, or the highest UID of a
    read-only `UID SEARCH ALL` when the server sends no `UIDNEXT`. Round 28: the first scan of an
    account (no saved generation, or an account change) records a boundary the same way, with
    `initial_scan = true`, so the same date split applies. Rows of a first scan follow the
    first-poll rules: they never merge and are not review-only. The boundary is kept across polls
    and pages until `last_uid` reaches it, then cleared (with `rescan_since` and `initial_scan`).
    The boundary is committed before any message is fetched, so a poll whose first fetch fails
    does not lose it (round 27). A poll that read every UID of the search up to the boundary
    (no 50-message cut before it, no error, no deadline stop) has covered the boundary and moves
    `last_uid` to it; UIDs at or below the boundary outside the 30-day `SINCE` window are skipped,
    as before. A failed poll keeps the boundary as it is.
  - **Inside the boundary (UID ≤ boundary) of a generation change, across generations,** a message
    merges with a stored row only when `raw_sha256` (SHA-256 of the complete raw message bytes as
    fetched) is equal and non-null and the stored row belongs to the same `account_id` (merges never
    cross accounts). The stored row then takes the new folder, `UIDVALIDITY` and UID; its classification,
    effects and review state stay untouched, and there is no new effect. Each stored row is
    re-keyed at most once per generation, so two identical copies stay two rows. A rescanned
    message that does not merge may still be a stored message whose copy was rewritten (a missing
    or changed `Message-ID`, re-encoded headers), so it is stored **review-only**:
    `needs_review_reason = 'rescan_unverified'`, no automatic Journey or ledger effect, and no
    model check queued. The applicant can still assign, reclassify or confirm it from the inbox.
  - **Beyond the boundary (UID > boundary), within a first scan, or with no boundary,** a message
    is a new delivery: it never merges, not even with identical bytes, and goes through the normal effect pipeline.
  - Truncated, oversized, size-unknown and unparseable messages store `raw_sha256 = NULL`. They are
    never merged, so the same UID can appear once per generation.
  - `message_id` has a plain (non-unique) index. A new row whose `Message-ID` is already stored is
    flagged `needs_review` (`needs_review_reason = 'duplicate_message_id'`, never auto-applied). The
    flag never merges or drops a row, and it applies across folders.
  - **Copies in another folder (round 30):** a new message without a reliable `Message-ID`
    (missing, so a generated `@radius.invalid` one) whose `raw_sha256` equals that of a row in
    another folder of the same account that already had an effect (`applied`) is stored, but
    review-only: `needs_review_reason = 'possible_copy'`, no automatic effect and no model check.
    Both rows are kept. This covers a filter or the applicant copying an applied reply into
    another folder, which would otherwise look like a new delivery. The inbox shows it as
    "Possible copy of an applied mail in another folder — please review".
* **No attachment or forwarded-message leakage:** the MIME walk skips the entire subtree of
  any attachment, `message/rfc822`, `message/global`, `text/rfc822-headers`,
  `message/global-headers`, `message/delivery-status`, `message/global-delivery-status`, and
  non-first parts of `multipart/report`. For DSNs, only allowlisted fields (`Action`, `Status`,
  `Final-Recipient`, and the returned original's `Message-ID`) are extracted. The 600-character snippet
  and the classification text come only from the top-level body: `text/plain` is preferred
  inside `multipart/alternative`; otherwise the first body part is used, HTML included. A root
  part that is an attachment has no text. HTML quote containers are removed before text
  extraction: `blockquote`, `div.gmail_quote`, `div[type=cite]`, Yahoo and Thunderbird quote
  wrappers, and an `<hr>` followed by a `From:`/`Von:`/`De:` header block. An **Outlook reply
  boundary** (`OutlookMessageHeader`, `#divRplyFwdMsg`, or a `From:`/`Von:` + `Sent:`/`Gesendet:`
  header block) ends extraction: it and everything after it, sibling nodes included, are
  dropped. Snippets and evidence quotes come only from this authored, quote-stripped text.
* **Privacy & snippet retention:** every API response carrying mailbox data (auto-apply
  status, activity timelines, external sheet suggestions, inbox list/targets/updates, and
  Today's focus alerts) sends `Cache-Control: no-store`. Bounded background cleanup in
  `app/cleanup.py` clears `snippet` to `''` and `evidence_quote` after **180 days**
  (`CLEANUP_EMAIL_SNIPPET_DAYS`) while keeping message metadata. The mail text is never stored
  beyond the snippet; model retries re-read the mail from IMAP by UID. Because Radius has no built-in login and auto-apply exposes
  mailbox content and send controls, set `APP_BIND=127.0.0.1` unless running behind an
  authenticating proxy.

## Matching tiers (automatic effects only on strong identity)

* **Strong (eligible for automatic effects):**
  1. **Exact bounce DSN (standard 3-part RFC 3464 shape only):** only standard 3-part DSNs bounce
     automatically. A report is accepted for automatic effects only when **all** of these hold:
     * Top level is `multipart/report` with `report-type=delivery-status` (case-insensitive) and a
       closing `--boundary--` delimiter, with no header or multipart defects.
     * The root and each of the 3 parts carry **exactly one** raw `Content-Type` header of
       `type/subtype` shape that parses under `policy.default` without any header defect
       (`InvalidHeaderDefect`, missing subtype, and so on). `get_content_type()`'s `text/plain`
       fallback is never used, so a missing, duplicated or defective `Content-Type` is malformed.
       Their `Content-Transfer-Encoding` and `Content-Disposition` headers must also parse without
       defects.
     * There are **exactly 3** top-level parts in order:
       1. `text/*`
       2. `message/delivery-status` or `message/global-delivery-status`
       3. a returned original (`message/rfc822`, `text/rfc822-headers`, `message/global`, or
          `message/global-headers`)
     * Each per-recipient block in part 2 is judged on its own (unfolded first): exactly one
       `Action: failed`, exactly one `Status` matching `5.x.x`, and exactly one `Final-Recipient`
       matching `rfc822;` plus one addr-spec (balanced angle brackets if present).
     * Part 3 is sliced directly from the original raw MIME body bytes between its header block and
       its boundary (never re-serialising an already-parsed part). Exactly zero or one
       `Content-Transfer-Encoding` header is accepted. **The transfer encoding is the parsed
       token:** the header is parsed with `policy.default` and its `.cte` (lowercased, comments
       removed) selects the decoder, never a raw string comparison. A defective header is
       malformed; `base64` decodes strictly (`validate=True`), `quoted-printable` decodes
       strictly (a stray `=` is malformed, and so is a padded soft break: before decoding, the
       raw encoded bytes are scanned for `=` followed by one or more spaces or tabs and then
       CR/LF; RFC 2045 decoders drop the padding and join the lines while Python's `quopri` keeps
       them apart, so a `Message-ID` folded into the returned `Subject` could otherwise surface
       as a header and cause a false bounce), and `7bit`/`8bit`/`binary` (or no header) is
       identity. Any other token is malformed. The same token-selected decoder is used for part
       3 and for every leaf inside a returned message.
       * For `message/rfc822` / `message/global`, the decoded bytes are parsed as a **full
         message** (`headersonly=False`, `policy=compat32`) and rejected on **any** parse defect in
         the message or its nested parts (including a missing inner closing boundary). The same
         bounded walk rejects a duplicated or defective `Content-Type`,
         `Content-Transfer-Encoding` or `Content-Disposition` header (parsed with
         `policy.default`) on every node, and decodes every leaf payload with the decoder its
         parsed `Content-Transfer-Encoding` token selects (see above); any decode failure is
         malformed.
       * For `text/rfc822-headers` / `message/global-headers`, the decoded bytes are parsed
         headers-only (`policy=compat32`) and rejected on any header defect or trailing body.
         That headers-only node is charged to the scan budget too.
     * Part 3 yields **exactly one** `Message-ID` header whose unfolded value is a single `<…>`
       token; that is the **only** ID used for matching (there is no `Original-Message-ID`
       fallback in `message/delivery-status`).
     * No traversal or scan limit (parts, depth, or bytes) is reached; hitting any limit fails
       closed as malformed. **One scan budget** (200 units) covers the whole report: every MIME
       node of every walk, every raw top-level part, every raw per-message / per-recipient block
       of `message/delivery-status` and `message/global-delivery-status`, and the headers-only
       returned node draw from it. A report must stay strictly under the budget: one that
       reaches 200 units is malformed.
     Anything else (2-part DSNs, 4-part DSNs, wrong part types/order, defects, scan-limit hits) is
     malformed and has no automatic effect (the existing review/needs-manual path for unknown mail
     still applies). The
     tuple `(original Message-ID, Final-Recipient)` must match one live email ledger row's
     `(message_id, target)`: the Message-ID exactly (only angle brackets stripped, case kept),
     the address case-insensitively. The tuple is checked again under the ledger lock when the
     bounce is applied, including a manual assignment (`409` if it does not match).
  2. **Reply chain:** `In-Reply-To` and `References` are read from the **raw undecoded**
     `compat32` header values (no RFC 2047 decoding; decoded values are used for display headers
     only). Every RFC 2047 encoded word (`=?charset?enc?text?=`, and any unterminated `=?…` to the
     end of its line) is treated as **opaque** and replaced with a space **before** stripping RFC
     5322 comments (nested parentheses and backslash quoted pairs) and quoted strings and
     extracting `<…>` Message-ID tokens. IDs or punctuation inside encoded words, comments, or
     quoted strings are ignored. Every parent ID outside comments across *all* `In-Reply-To` and
     `References` headers is checked against live ledger rows **and** manually completed
     `form_ready` rows marked as `sent` (in any mode; dry-run email previews stay excluded),
     comparing `Message-ID` values exactly (case-sensitive; only surrounding whitespace and angle
     brackets are normalised). If all parent IDs across both headers map to **exactly one**
     eligible ledger row, that row is a strong match; if they map to several different ledger
     rows, the mail is flagged as a conflict (`reference_conflict`) and routed to review.
  3. **Employer domain:** the sender's registrable domain (Public Suffix List with private
     suffixes, from the pinned `publicsuffixlist` package and its bundled list; no network fetch,
     so `acme.github.io` and `other.github.io` are different senders) equals the reservation target
     address's domain or the job/application URL's registrable domain, **and** that domain is
     neither generic (`gmail`, `googlemail`, `outlook`, `hotmail`, `live`, `yahoo`, `gmx`,
     `web.de`, `t-online`, `icloud`, `proton`, `aol`, `mail.com`, etc.) nor a shared ATS,
     **and** exactly one active application exists at that company, **and the sender is
     authenticated**. Authentication needs `RADIUS_APPLY_IMAP_AUTHSERV_ID`, the authserv-id
     your mail provider writes into the `Authentication-Results` header it adds (for Gmail
     `mx.google.com`). The topmost `Authentication-Results` header (the one the receiving
     provider adds; lower ones can be forged by the sender) must carry exactly that
     authserv-id and show `dmarc=pass` with `header.from` equal to the From domain, or else
     `dkim=pass` with `header.d` aligned to it (same registrable domain; `header.i` is never
     used). **Without `RADIUS_APPLY_IMAP_AUTHSERV_ID`, every domain-only match is weak**
     (`sender_domain_unauthenticated`, review only), so set it to get automatic stage changes
     from mail that is not a reply. Reply-chain and exact-bounce matches do not depend on it.
* **Weak (review only, never automatic effects):** shared ATS senders (Greenhouse, Lever,
  Personio, Workday, SmartRecruiters, Softgarden, d.vinci, SuccessFactors, Recruitee,
  Join, Workable, Ashby) with a company key in the subject/body, company-name-only matches,
  and title tie-break matches across multiple applications. Stored as suggestions
  (`match_strength = 'weak'`) for the user to confirm.
* **Digest reminder suppression:** Radius's own form-ready digest emails are suppressed **only**
  when the complete header block was parsed (a blank-line separator was found within the fetched
  bytes; truncated messages are **never** suppressed and are processed normally) and carries
  **exactly one** `Message-ID` header whose whole undecoded value, stripped of surrounding
  whitespace, is exactly `<id>` (at most the 998-character header line limit) and equals a row in
  `auto_apply_notifications`. This check applies
  on every parse path, including headers-only quarantines.
* **No effects ever (`other`, confidence 0.3):**
  * mail `From` the application/mailbox address itself;
  * mail with `Auto-Submitted` present and other than `no`. This is the **only** rule DSNs are
    exempt from (a DSN is `Auto-Submitted: auto-replied` by definition); every other rule in this
    list, including the bulk/list headers below, also applies to DSNs and suppresses their effect;
  * mail with any header whose name starts with `List-` (case-insensitive; e.g. `List-Id`,
    `List-Unsubscribe`, `List-Post`, or any non-standard `List-…` header) present (even empty),
    `X-Autoreply` or `X-Autorespond` present unless exactly `no`/`false`,
    `X-Auto-Response-Suppress` with a value other than empty or `None`, or
    `Precedence: bulk|list|junk`;
  * **every occurrence counts:** each of these headers is read with `get_all`, so if *any*
    occurrence signals auto-reply, bulk or list mail there is no automatic effect (a first
    `Precedence: normal` does not hide a later `Precedence: bulk`). An unreadable header counts as
    a signal. The same rules run on every parse path (full parse and headers-only quarantine);
  * out-of-office subjects (`Abwesenheit`, `Out of office`, `Automatic reply`,
    `Fuera de la oficina`, etc.);
  * calendar cancellations (`METHOD:CANCEL`);
  * job-board alert senders never match automatically.

  The reason is stored in `application_emails.no_effect_reason` at ingest, because the header
  signals are not kept on the row. Every automatic path re-checks it (and re-runs
  `no_effect_reason()` on the mail it has): initial ingest, thread-reply rematching, the locked
  pre-check before each model call or retry, and `apply_model_verdict`. Such a mail never queues a
  model check and never changes a Journey stage automatically. Only an explicit applicant action
  in the inbox (assign/confirm) can still apply an effect.

## Model check, then rules as a cross-check

Every mail with a strong match that is not excluded (own `From`, auto-reply, bulk, calendar
cancel, out-of-office) is stored with `model_status = 'pending'` and
`needs_review_reason = 'pending_model'`, and has no effect yet. After fetching, once the poll
has saved its cursor, the worker asks the selected ChatGPT model through `codex_runtime.generate`
(at most 5 calls per poll, 90 s each). Round 29: the model checks share the poll's deadline; no
check starts once it has passed (round 30: the deadline is checked immediately before each model
call, after its pre-checks, so slow pre-checks cannot start a call late) (a call already started can run up to its 90 s timeout). Checks
left undone stay `pending` and due, and the next poll re-reads and checks them. The prompt holds only the authored,
quote-stripped text (max 4000 characters), the subject, the matched job title and company, and
any calendar summary; it is never stored. The model answers
`{kind, addressed_to_applicant, decision_is_current, evidence_quote, confidence}`.

* **Agreement:** the model's kind drives the mail only when its confidence is at least **0.8**,
  its `evidence_quote` is found verbatim (whitespace-normalised only) in exactly the authored
  slice that was sent to the model, a decision kind (`rejection`, `interview`, `offer`) is
  `addressed_to_applicant` and `decision_is_current`, and the rules do not contradict it. A
  contradiction means the rules found a different decision kind; rules finding only an
  acknowledgement or nothing is not one. Then `model_status = 'confirmed'` and the effect is
  applied.
* **Guard veto:** the rules keep their guarded spans: sentences where a decision phrase matched
  but conditional, process or negation wording downgraded it ("Im Fall einer Absage…", "how to
  schedule an interview if your profile matches", "No nos gustaría invitarte…"). If the model's
  decision quote overlaps such a span, the model cannot override the guard, however confident it
  is: no automatic effect, review with `needs_review_reason = 'model_guarded'`.
* **Disagreement:** `model_status = 'disagreed'` with `needs_review_reason` `model_contradicted`,
  `model_unconfirmed` or `model_guarded`. The mail goes to review; when the rules and the model
  name different kinds, the UI offers both as separate choices.
* **Model unavailable and retry re-verification:** when the model is unavailable (not connected,
  quota, error, timeout, malformed answer), nothing is applied. The mail stays `pending_model` and
  is retried at +1 h, +6 h and +23 h after it arrived, by re-reading it from IMAP by UID (same
  account, folder and `UIDVALIDITY` only; a mail of another account uses up a retry instead). Under the inbox lock right before each retry's model call (and
  again inside `apply_model_verdict`), `no_effect_reason()` is re-applied first (if any no-effect
  signal applies — auto-replies, bulk mail, out-of-office, calendar `METHOD:CANCEL`, or own From —
  no model call is made, `model_status` is cleared, `kind` stays `other`, and no Journey stage is
  changed), then the match and open state are recomputed from the re-parsed mail under the current
  configuration, and the prompt is built from that fresh result. The
  recomputed match must still identify the **same** target (the same ledger row, job, or sheet row)
  as the stored mail, and that job/application must still be open; if the target differs, is no
  longer open, or disappeared, no model call is made and the mail goes to review only
  (`needs_review_reason = 'match_changed'`, `match_strength = 'none'`). Likewise, if
  `match_strength` is no longer `strong`, the updated strength is persisted and the mail becomes
  review-only without applying any effect. After the third retry or 24 h it becomes
  `model_unavailable` and stays in review. Polling never waits on the model, and a model failure
  never fails the poll.
* Only `model_kind`, `model_confidence` and `evidence_quote` (at most 300 characters) are
  stored, and the quote only when it passed validation (found verbatim in the authored slice).
  A quote that failed is never stored: `evidence_quote` stays empty and `model_quote_invalid`
  is set (the inbox shows "its quote was not found in the mail"). An applicant action on the
  mail clears a pending check.

## Rule classification and guards (DE/EN/ES)

Quoted reply history is stripped before classification: lines starting with `>`, and
everything after `On … wrote:`, `Am … schrieb …:`, `El … escribió:`,
`-----Original Message-----`, `----- Ursprüngliche Nachricht -----`, or a
`Von:`/`From:` + `Gesendet:`/`Sent:` header block. Wrapped lines are joined and apostrophes
and quote marks normalised before matching.

| kind | rules & guards |
| --- | --- |
| `bounce` | Exact DSN only (see the matching tiers). Non-matching 5.x.x DSNs become `other` with no effect. |
| `delivery_delay` | DSN with `Action: delayed`/`relayed`/`delivered` or `4.x.x` status. No effect. |
| `interview` | Requires an affirmative invitation addressed to the applicant (e.g. "would like to invite you", "We'd like to invite you to a Teams video call", "möchten Sie … einladen/kennenlernen", "laden Sie … ein", "nos gustaría invitarte/invitarle", availability requests for an interview or call in EN/DE/ES) or qualifying calendar evidence. Booking links only corroborate affirmative wording. |
| `offer` | Offer wording in DE/EN/ES. |
| `rejection` | Clear rejection wording in DE/EN/ES, including "nicht weiter berücksichtigen" and softer English and Spanish forms. Outranks `acknowledgement` when both appear. |
| `request` | Requests for documents, salary expectations, or assessments (HackerRank, Codility, aon, cut-e, etc.). |
| `acknowledgement` | Receipt confirmations in DE/EN/ES. |
| `unparseable` / `too_large` / `size_unknown` | Quarantine rows (metadata only, empty snippet, routed to review, no effects). |
| `other` | No class matched, or a no-effect / `METHOD:CANCEL` mail (confidence 0.3). |

* **Conditional and process wording** in the same sentence guards rejection, interview and
  offer: "Im Fall(e) einer Absage", "falls", "sollten wir", "how to schedule", "next steps may
  include", "if/should your profile", "selected candidates", "in the event", and similar.
* **Negation** in the same clause guards interview and offer: "won't", "will not", "not",
  "nicht", "kein", "no nos gustaría", "no podemos". It does not guard rejections, which are
  negative by nature. A guarded match counts as `acknowledgement`.
* **Calendar evidence:** an `.ics` counts as interview evidence only if it is
  `METHOD:REQUEST`, and one `VEVENT` on its own has one of the applicant's own addresses as an
  `ATTENDEE` **and** a `SUMMARY`/`DESCRIPTION` mentioning an interview or conversation word, or
  the matched job title or company. Nested components (`VALARM`) do not count, and the
  `METHOD` in the calendar body wins over the MIME `method=` parameter when they disagree.

Confidence: `0.9` for one clear class (or substantive + acknowledgement), `0.6` when several
substantive classes match (review), `0.3` for `other`, `0.0` for quarantine kinds.

## Effects, Journey serialisation, exact undo, and sheet rank

Automatic effects run **only** when `match_strength == 'strong'`, `confidence >= 0.8`,
`needs_review_reason IS NULL`, and, for a stage change (rejection, interview), a confirmed
model check.

* **Lock order:** the inbox poll lock `(85793011, 15)` (session-level, try-only) → the
  `auto_apply_authorise` advisory lock `(85793011, 12)` or the cursor lock `(85793011, 14)`
  (transaction-level, one short transaction each) → the email row → the ledger rows → the Journey
  rows. Nothing ever waits on the poll lock (a busy poll is skipped), so holding it across IMAP I/O
  cannot deadlock with the short transactions taken inside the poll or with any other writer. Every
  inbox transaction that may touch ledger or Journey rows takes the shared
  `auto_apply_authorise` advisory lock `(85793011, 12)` first, then locks and re-reads the email
  row, the ledger rows and the Journey rows, in that order. This covers poll persistence,
  model results, review and assign actions, undo, and the form-confirmation Message-ID write.
  Journey writes then take the same sequence as `set_job_application` (`Job`
  `FOR UPDATE KEY SHARE`, `hold_profiles`, `JobApplication` `FOR UPDATE`) and re-read the
  canonical stage under it.
* **Eligible stages:** automatic `interview` and automatic `rejection` apply **only** from
  `waiting_for_reply` or `automated_application` (never from `open`, `in_gots_hand`, `new`,
  `interview`, `accepted`, or terminal stages).
* **Manually completed forms:** a `form_ready` row the applicant marks as `sent`, in either
  `dry_run` or `live` mode, participates in candidate and reply-chain matching like a live email
  row (dry-run email previews remain excluded).
* **Exact bounces:** flip the matched live ledger row to `needs_manual` (`reason = 'bounced'`)
  and release only an auto-created `automated_application` back to `new` (explicit user
  decisions stay untouched). **Daily-limit sends stay counted:** `live_sends_today` counts
  rows with `send_attempted` by their send time regardless of current state.
* **Thread parent confirmation and reply rematching:** a strong acknowledgement, interview, request
  or offer stores its `Message-ID` on a form/email ledger row that has none, so later replies match
  by reply chain. A weak or flagged mail writes it only after the applicant confirms. Whenever a
  confirmed message records a new thread parent `Message-ID` on a ledger row, Radius also finds
  unmatched stored messages from the last 30 days whose `In-Reply-To`/`References` contain that ID
  (bounded to 50 messages) and re-runs matching for them. Rematched messages go through the
  `no_effect_reason()` rules (both persisted `no_effect_reason` from initial ingest and re-checked
  on rematch/refetch before any model retry or effect), so auto-replies, bulk mail, out-of-office,
  calendar cancellations, and own-From messages never queue a model check or change a Journey stage;
  other newly strong-matched replies are queued for the model check.
* **Exact undo:** each applied effect persists `effect_record` on the email row
  (`job_application_id`, prior `status`/`previous_status`, written `updated_at`, inserted
  `ApplicationMomentumEvent.id`, whether the effect created the Journey row, and any ledger
  id/prior terminal state). Re-applying an applied effect keeps the original record. Undo
  checks under the same locks that the current row still has the written `updated_at` and
  status; if it changed since, undo refuses (`409` with `"changed since"`) and leaves
  everything untouched. Undo deletes only its recorded momentum event id, deletes a Journey
  row the effect created (instead of restoring a synthetic `new`), never restores ledger state
  `sending` (restores the prior terminal state), and suppresses the focus alert
  (`focus_suppressed`).
* **Sheet sync rank:** sheet imports never move a stage backwards across
  `new < open/in_gots_hand < waiting_for_reply/automated_application < interview < accepted`
  (terminal states `rejected`/`closed`/`not_interested` are only set from terminal sheet
  statuses, and Round-1's explicit-decision protection still applies). Sheet-only targets are
  never changed by the inbox; a mail only records a suggestion for the sheet row.

## API and UI

* `GET /api/v1/auto-apply/inbox` (paged; filters `needs_review`, `action_needed`,
  `unmatched`, `all`; `Cache-Control: no-store`). Each item carries `model_status`,
  `model_kind`, `model_confidence`, `evidence_quote`, `model_quote_invalid`, and `effect_preview`
  (`{action, text}`: what confirming it would actually do).
* `GET /api/v1/auto-apply/inbox/targets` (assignable applications; `Cache-Control: no-store`).
* `POST /api/v1/auto-apply/inbox/{id}` with
  `{kind?, application?: {auto_application_id | job_id | external_application_id}, ignore?, undo?, confirm?}`:
  * `application` must contain **exactly one** of `auto_application_id`, `job_id`, or
    `external_application_id` (`422` otherwise); linked IDs are derived server-side.
  * Applying a low-confidence (`< 0.8`), weak-matched, or flagged classification requires
    `confirm: true` (`409` otherwise). The response includes the updated `effect_preview`.
* `POST /api/v1/auto-apply/inbox/{id}/preview` with `{kind?, application?}` returns
  `{effect_preview}` for a classification or assignment without changing anything. The UI's
  confirmation prompt shows this server text (for example "This will move X to Interview", or
  "Record as suggestion for the sheet row (…)" for sheet-only targets), never its own guess.
* The inbox list keeps one abortable request per (tab, offset) and ignores stale responses;
  after an action it re-fetches the tab and page shown **now** (not the ones the action started
  on) and clamps the offset to the last page.
* When the rules and the model disagree, the mail shows both kinds as separate choices
  ("Rules: Received" / "Model: Rejection"); the chosen kind is sent to the preview and the
  mutation.
* In **Settings → Auto-apply**, live status and counts refresh separately from the editable
  settings form so inbox actions never reset unsaved form fields.
