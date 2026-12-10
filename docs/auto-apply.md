# Auto-apply (v1 spec)

Radius can apply on the applicant's behalf to well-matching jobs by email from a
dedicated application mailbox, and creates **"Open to complete"** reminders (with an
optional digest email) for jobs whose only channel is a web form (**v1 has no browser
automation in auto-apply** — interactive Apply Prep on the job page is a separate
user-driven feature).
It is opt-in, starts in **dry-run**, and is built around one invariant:

> **Never apply twice, never apply where the applicant is already active, never auto-apply to
> the very best matches (those stay manual).**

LinkedIn is out of scope for v1 (automating LinkedIn breaks its terms). LinkedIn URLs are
always excluded (`linkedin_excluded`).

## Settings and server-side live gate (`auto_apply_settings`)

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | false | Master switch. Off = the worker only imports the sheet and polls the inbox (no planning, sending, or form-ready reminder digests). |
| `mode` | `dry_run` | `dry_run` plans and prepares without ever sending emails; `live` sends email applications automatically. In both modes, form-only jobs go straight to `needs_manual` (`form_ready`) with no browser run. |
| `min_score` | 60 | Lowest match score (0–100) that is auto-applied. |
| `manual_score` | 85 | Jobs at or above this score are "very fitting" and left to the applicant. |
| `daily_limit` | 5 | Max live email sends per UTC day (counts only `channel = 'email'` with `send_attempted`). |
| `channels` | `["email","form"]` | Allowed channels. |
| `sheet_url` | null | Google Sheets link (read-only, "anyone with the link can view"). |
| `sheet_interval_minutes` | 30 | Import interval. |
| `inbox_enabled` | false | Read the application inbox (IMAP) and run the inbox model check. See `docs/auto-apply-inbox.md`. |
| `settings_version` | 1 | Bumped by a save that changes `min_score`, `manual_score` or `channels`; stored on every planned row. |

### Server-side live gate (`RADIUS_AUTO_APPLY_LIVE`)

Radius endpoints have no app-level authentication; production deployments run behind an OIDC
forward-auth proxy, while Compose binds `0.0.0.0` by default for local convenience. To ensure
an unprotected API cannot trigger real outbound applications unless the operator explicitly
opted in on the server, live email sending needs a server environment gate (set it on both
`app` and `auto-apply-worker`):

* **`RADIUS_AUTO_APPLY_LIVE=1`** enables live mode for **email applications only**. Without it,
  `PUT /api/v1/auto-apply` with `mode="live"` returns **409 Conflict**, and the worker leaves
  live rows untouched (never consuming a live `ready` row as `dry_run_done`). Live and dry-run
  rows are separate; mode is fixed when planned.
* **No browser automation in auto-apply (v1):** auto-apply never opens employer web pages or
  submits web forms. A job whose only channel is a form, in **both** `dry_run` and `live`
  modes, goes straight to `needs_manual` with reason `form_ready` once its documents are
  ready. Because nothing is sent to the employer, there is no dry-run distinction for forms.
  Interactive Apply Prep on the job page remains a separate user-driven feature.

**Rollout order:**

1. **Dry run** (default): check the planned rows, documents, email dry runs, and
   **Open to complete** form reminders.
2. **Live email + form reminders:** set `RADIUS_AUTO_APPLY_LIVE=1`, configure SMTP (and
   optionally `RADIUS_AUTO_APPLY_NOTIFY_TO` for digest reminders of web-form jobs), and switch
   to *Live*. Email applications send automatically; web-form applications are flagged
   **Open to complete** with their apply link.

The inbox has its own switch (`inbox_enabled`, default off). The `RADIUS_APPLY_IMAP_*` variables
alone never start IMAP polling or model calls, and switching it off stops a running poll before
its next model call or effect. Automatic stage changes from employer mail that is not a reply to
an application Radius sent also need `RADIUS_APPLY_IMAP_AUTHSERV_ID` (your provider's
authserv-id, e.g. `mx.google.com`); without it such mail is review only. See
`docs/auto-apply-inbox.md`.

### Mail credentials and form-ready notifications

The SMTP mailbox comes from environment variables, never from the UI or the database:
`RADIUS_APPLY_SMTP_HOST`, `RADIUS_APPLY_SMTP_PORT` (default 587, STARTTLS; 465 = implicit TLS),
`RADIUS_APPLY_SMTP_USER`, `RADIUS_APPLY_SMTP_PASSWORD` or `RADIUS_APPLY_SMTP_PASSWORD_FILE`,
`RADIUS_APPLY_FROM`. The API never returns any email address or credential: `smtp` and `notify`
report only booleans (`configured`, plus `recipient_configured`/`recipient_owned` for `notify`).

`RADIUS_AUTO_APPLY_NOTIFY_TO` (optional, single email address, env-only, never stored, logged, or
returned by the API) must be **the applicant's own address**: it is accepted only if it equals,
case-insensitively, `RADIUS_APPLY_FROM`, an address in `RADIUS_APPLY_ADDRESS_ALIASES`, or the
email in the profile's application details (if the profile has one). SMTP/IMAP login names do not
count. Any other valid address disables reminders and logs only the fixed code
`notify_to_not_owned` (never the value); the settings API then reports `notify.recipient_owned:
false` (and `configured: false`). It enables digest reminder emails when web-form rows enter
`needs_manual` with reason `form_ready`. It is validated fully — the local part by the existing
RFC 5322 `atext` rules, and every domain label 1–63 characters of `[A-Za-z0-9-]`, not starting or
ending with `-`, with at least two labels. An invalid value disables notifications and logs only
the fixed code `notify_to_invalid`. Digest reminders require auto-apply to be enabled
(`settings.enabled`), an owned `RADIUS_AUTO_APPLY_NOTIFY_TO`, and `RADIUS_APPLY_SMTP_*`; they do **not**
require live mode or `RADIUS_AUTO_APPLY_LIVE` (reminders work in `dry_run` too, because a
reminder to the user's own mailbox is not an employer-facing application). If unset or when
auto-apply is off, no notification is sent.

* **Fenced claims, recheck, per-job reservations, batching & retries:** each worker cycle (when
  `settings.enabled` is true) claims up to 20 un-notified `form_ready` rows with
  `FOR UPDATE SKIP LOCKED`, writing a UUID `notify_claim_token` and `notify_claimed_at` with a
  **15-minute lease**. At claim time:
  * stale `reserved` leases older than 15 minutes are expired from `auto_apply_notified_jobs`;
  * any row whose job now has a per-job send receipt (`auto_apply_send_receipts`), a Journey
    application, a sheet row, or an active company block is skipped (`notified_at` set with
    `notify_skipped = true`);
  * per-job reservations are inserted into `auto_apply_notified_jobs` (`job_id` PK, `claim_token`,
    `state` `reserved|notified`, `reserved_at`) for every job in the vacancy group using
    `ON CONFLICT DO NOTHING` — independent of `auto_applications` and `user_profiles`, so
    deduplication survives both profile replacement and vacancy-group merges. A conflict with a
    `notified` row skips the job permanently (`notify_skipped = true`); a conflict with an active
    `reserved` row defers until the lease expires.
  For the remaining claimed rows, Radius generates a `<radius-notify.{uuid4}@{domain}>`
  `Message-ID`, records `(message_id, sent_at, row_count)` in `auto_apply_notifications`, and
  sends one digest email (plain text + simple HTML) with subject
  `Radius: N application(s) to complete` strictly to `RADIUS_AUTO_APPLY_NOTIFY_TO` (never an
  employer address) under a **60 s SMTP budget**: before each SMTP command the socket timeout is
  set to the remaining budget and the send stops if none remains; authentication uses a single
  `server.auth()` attempt (`PLAIN` preferred, else `LOGIN`, else definite failure — never
  `SMTP.login()`); right before `DATA`, a short lock-free read re-checks the master switch
  (`settings.enabled`) and that the recipient is still owned (`RADIUS_AUTO_APPLY_NOTIFY_TO`
  unchanged and equal to `RADIUS_APPLY_FROM`, an alias, or the current profile email), reading the
  switch and the profile email from one `REPEATABLE READ READ ONLY` snapshot bounded by a 5 s
  `statement_timeout` (a timeout or read error counts as a mismatch) — on a
  mismatch no `DATA` is sent, SMTP is closed, and the reservations and digest ID are released by
  `claim_token` as a definite failure **without** backoff penalty (`notify_attempts` unchanged; the
  rows are re-claimed once the configuration is valid again; fixed log code
  `form_ready_notify_recipient_changed`); a `250` reply to `DATA` is delivered even when it arrives late, transitioning
  `auto_apply_notified_jobs` to `notified` by `claim_token` (even if the profile/ledger row was
  deleted mid-flight); any error *after* `DATA` started is **ambiguous** (the digest `Message-ID`
  and `reserved` rows stay in place so a later claim may re-send after the 15-minute lease); any
  error *before* `DATA` is a definite failure that deletes the `auto_apply_notified_jobs` rows by
  `claim_token` (even if the ledger row is gone), removes the unused digest ID, and backs off
  (5 m, 15 m, 1 h, 4 h; max 5 attempts before logging `form_ready_notify_gave_up`, measured from
  failure time). Finalisation updates only rows whose `notify_claim_token` still matches and
  clears `notify_claim_token` / `notify_claimed_at`; row `state`/`reason` are never modified. An
  expired lease can be reclaimed by another worker, and the first worker's late finalisation
  changes nothing.
* **Content & inbox isolation:** each entry lists only job title, company, match score, and apply
  URL (never CV text or sheet notes). The inbox suppresses a message **only** when a complete
  header block (blank-line separator within the fetched bytes, never a truncated message) carries
  **exactly one** `Message-ID` header whose whole undecoded value, stripped of surrounding
  whitespace, is exactly `<id>` and equals a recorded row in `auto_apply_notifications`; there is
  no header-marker or From-address skip filter.

## Manual-application sheet import

* Accept a normal Sheets URL (`/spreadsheets/d/<id>/edit#gid=<gid>` or `?gid=`) and convert it to
  `https://docs.google.com/spreadsheets/d/<id>/export?format=csv&gid=<gid>`; also accept
  `/pub?output=csv` and direct `export?format=csv` URLs. Only `docs.google.com` hosts.
  Fetch through the repository's public-host-checked HTTP client (bounded size/time/redirects).
* Columns are found by header aliases (case/accents-insensitive):
  title `Puesto|Position|Title|Job|Stelle`, company `Empresa|Company|Firma|Unternehmen`,
  location `Location|Ubicación|Ort`, status `Estatus|Status|Estado`,
  date `Último movimiento|Last update|Date|Datum`, link `Link|URL`.
  **Every other column (notably `Notes / Salary`, which holds passwords) is discarded at
  parse time and never stored or logged.**
* Status mapping: empty status and no date → `planned`; empty status with a date or `TBD`
  → `applied` (waiting); `No`/`Rechazado`/`Rejected`/`Absage` → `rejected`;
  `Ya no disponible`/`Closed`/`Not available` → `closed`; `Entrevista`/`Interview` →
  `interview`; `Oferta`/`Offer`/`Accepted` → `accepted`; anything else → `applied`.
* Date: `2/oct/26`, `18/sep/26` (Spanish/English month abbreviations, `d/mon/yy`), ISO, and
  `dd.mm.yyyy`. Unparseable → null.
* Validation and atomic publish:
  * A response with no header row, missing title/company columns, or **0 data rows when the
    last good set had more than 3 rows** is rejected as a failure and the last good set is kept.
  * The sheet is fetched without holding any database lock, and job matches are computed outside
    the lock in bounded batches. The publish runs in one short transaction taking a non-blocking
    transaction-level `pg_try_advisory_xact_lock` on the import key (coalescing concurrent imports
    with `"import already running"`), then the shared `auto_apply_authorise` advisory lock, then
    locking `auto_apply_settings` `FOR UPDATE`, requiring `settings.sheet_url IS NOT DISTINCT FROM
    import_url` (aborting without publishing if changed or cleared), and replacing the rows. No
    session-level lock is held across the fetch, and only one pooled connection is used at a time.
  * **Stale fetches never publish and every-stage failure recording:** the import reads
    `sheet_generation` before fetching and publishes only if the generation under the publish lock
    is still the same (otherwise a newer import has published meanwhile and this result is
    discarded with `discarded: true`). The entire import (fetch, parse, match, and publish) is
    wrapped so any exception rolls back and, in a new transaction, records `sheet_last_error` and
    `sheet_last_attempt_at` **only if** `sheet_url` and `sheet_generation` still match what the
    import started with (never overwriting a newer success or a changed URL).
  * **Fresh sheet required for live email:** a failed import never deletes or replaces the last
    good imported rows. Whenever `sheet_url` is configured, live email authorisation is deferred
    (`reason = 'sheet_stale'`, `next_attempt_at = now + 15 min`, not counted as progress for the
    worker's no-sleep loop) inside the authorising transaction if no import of the configured URL
    has ever succeeded, if the latest import attempt failed, or if the last successful import is
    older than `max(2 × sheet_interval_minutes, 6 h)`. With no `sheet_url` configured, there is no
    deferral.
* Rows are stored in `external_applications` with normalised `url_key` (btree-indexed),
  `title_key`, and `company_keys` (GIN-indexed). Role matching and role dedupe compare the
  normalised job URL and `raw_metadata.apply_url` against `url_key`, or overlapping
  `company_keys` plus equal `title_key` (no SQL `ILIKE` prefilter on raw names and no result
  cap before exact matching, so umlauts/accents like `Müller` / `Muller` always match).
* Journey sync and momentum:
  * An **explicit decision** in Radius means `auto_created = false`, OR `previous_status IS NOT NULL`,
    OR `status <> 'new'`. Matched sheet upserts (and auto-apply `sent` upserts) use an atomic
    `INSERT … ON CONFLICT DO UPDATE … WHERE (auto_created IS TRUE AND previous_status IS NULL AND status = 'new')`
    so explicit decisions are never overwritten.
  * Sheet momentum events carry `source = 'sheet'` and `sheet_row_key` in
    `application_momentum_events` (unique per `(profile_id, event_type, sheet_row_key)`) and are
    counted once per sheet row key whether or not the row is matched to a Radius job now.

## Eligibility and send-boundary re-authorisation

A job is a candidate when all of these hold:

1. Job is active, not expired, not a LinkedIn URL (canonicalised host: lowercase, trailing dot
   stripped, IDNA-encoded), and has an unambiguous allowed channel resolved via the single
   `resolve_channel(job, settings, smtp_configured)` helper (used identically at planning,
   preparing, and final authorisation):
   * **Email evidence:** text is split into clauses on `.`, `;`, `!`, `?` (whether or not
     whitespace follows; dots inside email addresses, URLs, host names and numbers never split),
     line breaks, and immediately before `Fragen`, `questions`, `Rückfragen`, `Ansprechpartner`,
     `contact`, `Kontakt`. An email address is accepted only when application-intent wording
     sits in the **same clause** as the address and that clause is **not negated** ("do not
     send", "don't send", "never send", "nicht an … senden", "keine Bewerbungen an",
     "no envíes", "no se aceptan", "… are not accepted", "… werden nicht berücksichtigt",
     "… no serán consideradas"). Negation and intent wording are matched on the clause with
     every address replaced by a placeholder token, so wording around an address counts
     (`nicht an jobs@acme.example senden`). `raw_metadata.application_email` goes through the
     same check against the description.
   * **Addresses are never shortened.** The local-part pattern accepts the full RFC 5322 `atext`
     set (``! # $ % & ' * + - / = ? ^ _ ` { | } ~`` plus ASCII letters and digits), so addresses
     such as `o'connor@acme.de` and `jobs+berlin@acme.de` stay whole. An address is taken exactly
     as matched, and its domain must have a registrable domain under the Public Suffix List. When
     either boundary is ambiguous — the character directly before the match is an `atext`
     character, a dot, `@` or a letter (as in `.jobs@acme.de`, `a..b@acme.de`, `+jobs@acme.de`,
     `'jobs@acme.de'`), a letter the pattern did not consume follows it (as in
     `jobs@acme.de.Über uns`), or a capitalised label follows a complete domain (as in
     `jobs@acme.de.Send your CV`) — Radius does not guess: the job gets **no email channel**
     (a form may still be used). `jobs@acme.de. Send your CV` (with a space) is an ordinary
     sentence end and yields `jobs@acme.de`.
   * **Form:** a public non-LinkedIn http(s) `apply_url` / job URL.
   * If neither email nor form is unambiguous, the row is marked `needs_manual` (`ambiguous_channel`).
2. `min_score <= match_score < manual_score` on a current, non-stale `ProfileJobMatch` with a
   **non-null**, current `score_version` (`current_score_version()`).
3. **Role dedupe (permanent, surviving profile replacement and vacancy-group merges):** no
   `auto_apply_send_receipts` row for **any `job_id` in the job's current vacancy group**
   (whatever the profile); no `JobApplication` for any job in the vacancy group with
   `status <> 'new'`; no live `auto_applications` row for the vacancy matching
   `mode = 'live' AND (state <> 'skipped' OR send_attempted)`; no sheet row matching by
   `matched_job_id`, `url_key`, or overlapping `company_keys` + equal `title_key`.
4. **Company dedupe (active only):** no active application at an overlapping company key:
   * Radius `JobApplication` in `open, in_gots_hand, waiting_for_reply, automated_application,
     interview, accepted`;
   * sheet rows in `planned, applied, interview, accepted`;
   * live ledger rows in flight (`queued, preparing, ready, sending`), OR a `sent` live ledger
     row **unless the job's current Journey stage is terminal (`rejected`, `closed`,
     `not_interested`)**. An explicit `new` stage does *not* release the company block while
     role dedupe stays permanent.
   * an **uncertain send**: a live row in `uncertain`, or in `needs_manual` with
     `send_attempted`, blocks every role at its company until the applicant resolves it. An exact
     bounce (`needs_manual`, reason `bounced`) proves the mail never arrived and releases the
     company.
   * Company keys: casefold, strip accents, drop legal suffixes (`gmbh, ag, se, kg, co, mbh,
     inc, ltd, llc, plc, ug, e.v., group, holding`), drop punctuation; names containing `/`, `|`,
     ` & ` or parentheses yield multiple keys (`nordsol / AuWerk r.e.` → `{auwerk re, nordsol}`).
5. **Email-only daily quota and fresh sheet:** the daily live limit applies **only** when the
   resolved channel is `email` (counting only rows with `channel = 'email'` and
   `send_attempted = true`; `form_ready` rows are never deferred by quota and manually marked
   forms never count). For live email, if `sheet_url` is configured, the sheet must not be stale
   or failed (checked inside the authorising transaction).

### Re-authorisation at the send boundary

Before any live email send begins — **before SMTP transmission (`DATA`)** — inside a
`synchronous_commit = on` transaction following the strict E1 lock order (`auto_apply_authorise`
advisory lock `(85793011, 12)` → non-blocking `vacancy_identity_writer` advisory lock
`(85793011, 6)` → settings row → ledger rows → `job_applications` rows; the vacancy indexer takes
`(85793011, 6)` before `jobs`/`user_profiles`/`job_applications` and never takes `(85793011, 12)`,
settings, or ledger rows, so no deadlock with the indexer is possible):

* **Vacancy identity writer lock:** before the final eligibility check, the authorising transaction
  acquires `reserve_vacancy_identity_writer(session, wait=False)` (`pg_try_advisory_xact_lock(85793011, 6)`).
  If a vacancy-group merge is in progress, the row is deferred immediately (`reason = 'vacancy_index_busy'`,
  `next_attempt_at = now + 1 min`) and nothing is sent; otherwise the lock is held through the
  final eligibility check and receipt commit so concurrent merges wait or defer until the receipt
  is committed.

* For live email, the message is built and serialised to bytes (`message.as_bytes(policy=SMTP)`),
  the SMTP connection is opened and authenticated via one `server.auth()` attempt (`PLAIN`
  preferred, else `LOGIN`, else definite failure — never `SMTP.login()`), and `MAIL FROM` and
  `RCPT TO` run with their reply codes checked **before** the authorising transaction starts. A
  30 s deadline is computed when `RCPT TO` succeeds. `NOOP` runs **before** opening the
  authorising transaction (never under the database lock) with the absolute deadline and monotonic
  clock passed into `_smtp_noop_check`: its socket timeout is bounded by the remaining time, and
  after the reply arrives or an exception is raised the deadline is checked **first** so any
  expiry classifies as `timeout` regardless of the reply or exception (only within the deadline is
  a non-250 reply classified as `connect_failed`). Next, the authorising transaction opens and
  checks out its database connection **first**, then immediately before the first `SET LOCAL`
  computes the remaining time: if under 1 s remains, it rolls back and takes the timeout path
  (`RSET` best effort, close, retry with `send_attempted = false`); otherwise
  `SET LOCAL transaction_timeout` is executed as the **first** statement (PostgreSQL 17, rounded
  down in ms, with `lock_timeout` and `statement_timeout` set to the same value; SQLSTATE `25P04`
  maps to `timeout` like `55P03`/`57014`). The authorising transaction's commit/exit sits inside
  the `data_started = false` pre-DATA region, and Radius re-checks the wall clock **after commit,
  before `DATA`**: if the deadline has passed or a commit exception occurs (for example a lost
  commit acknowledgement), `DATA` is not called, SMTP closes (`RSET` best effort), and a new
  transaction deletes receipts written for that `claim_token` (even if the ledger row is already
  gone) and resets the row to `ready` with `send_attempted = false` **only if** it is still
  `sending` with our `claim_token` (otherwise the commit never happened and the existing retry
  path applies). After the `sending` commit and clock check, the only network call is
  `server.data(bytes)`; once `data()` has started, any exception or non-250 reply becomes
  `uncertain`.

* Re-verify `RADIUS_AUTO_APPLY_LIVE=1`, `settings.enabled`, `settings.mode == 'live'`, and that
  the row's channel is still allowed. Selecting the next `ready` row already takes the
  `auto_apply_authorise` advisory lock first (E1 order).
* Re-run all eligibility checks using the unified `resolve_channel(job, settings, smtp_configured)`
  and recompute `company_keys`. Any mismatch against the reservation marks the row `skipped`
  (`target_changed`) with no send attempted and returns it to planning.
* Recompute the prepared documents' input digest, revisions, language, and render ID. Stale
  checks fail closed: a missing fresh digest or missing render ID sends the row back to
  `preparing` (no send attempted).
* For live email, commit `state = 'sending'`, `send_attempted = true`, `claim_token`,
  `sending_started_at`, and one profile-independent `auto_apply_send_receipts` row per `job_id` in
  the vacancy group (tagged with `claim_token`) synchronously before `DATA`. Form rows never enter
  `sending` and never set `send_attempted = true` because v1 never submits forms; resolving a
  `form_ready` row as `sent` writes the same per-job receipts in the same transaction.
* **Profile deletion disables auto-apply, and cleanup keeps receipted jobs:** deleting the profile
  sets `auto_apply_settings` to `enabled = false, mode = 'dry_run'` in the same transaction
  (enforced in both the profile deletion path and an `AFTER DELETE ON user_profiles` trigger), while
  keeping `auto_apply_send_receipts` and `auto_apply_notified_jobs` intact. Background closed-job
  cleanup (`app/cleanup.py`) also excludes every job referenced by `auto_apply_send_receipts.job_id`
  or `auto_apply_notified_jobs.job_id`, preserving their `job_vacancy_groups` and
  `job_vacancy_identities` rows so re-ingested copies of the same listing stay ineligible even
  after profile deletion and pruning. The user re-enables auto-apply explicitly on a replacement
  profile.

## Ledger, receipts, ownership lease, and `send_attempted`

Key `auto_applications` columns: `id, profile_id, job_id, vacancy_key, company_keys, channel,
target, mode, state, reason, attempts, next_attempt_at, claim_token (uuid), sending_started_at,
send_attempted (bool), rearmed_at, planned_score, planned_content_hash, message_id, documents,
log, created_at, updated_at, sent_at, notified_at, notify_skipped, notify_attempts,
notify_next_attempt_at, notify_claim_token (uuid), notify_claimed_at`.

Supporting tables:
* `auto_apply_send_receipts` (`id, job_id unique, vacancy_key, company_key, channel,
  first_attempt_at, claim_token, auto_application_id nullable ON DELETE SET NULL`): one row per
  `job_id` in the vacancy group at receipt time, with no foreign key to `user_profiles`, so send
  receipts survive profile replacement and cover vacancy-group merges by construction. Written in
  the live email authorising commit and when resolving a `form_ready` row as `sent`; rolled back by
  `claim_token` on proven pre-DATA aborts (even if the ledger row is gone) and on
  `confirm_not_sent`.
* `auto_apply_notifications` (`id, message_id unique, sent_at, row_count`): records digest
  `Message-ID`s for exact inbox suppression.
* `auto_apply_notified_jobs` (`job_id PK, claim_token, state reserved|notified, reserved_at`):
  profile-independent per-job reminder reservations inserted with `ON CONFLICT DO NOTHING` at
  claim time, updated to `notified` by token on SMTP acceptance, deleted by token on definite
  failure, and kept `reserved` on ambiguous failure so a later claim may re-send after the
  15-minute lease.

States: `queued → preparing → ready → sending → sent` (live email), `→ needs_manual` (form
`form_ready` in both modes, or manual blocker), or `→ dry_run_done` (dry-run email); terminal
`needs_manual`, `failed`, `skipped`, `uncertain`.

* **`send_attempted` & receipts:** set to `true` (and per-job receipts inserted in
  `auto_apply_send_receipts` with `claim_token`) in the exact same synchronous commit that sets
  `state = 'sending'` before live email SMTP `DATA`. The unique partial index enforces uniqueness
  on `(profile_id, vacancy_key)` where `mode = 'live' AND (state <> 'skipped' OR send_attempted)`,
  while `auto_apply_send_receipts.job_id` enforces uniqueness across profile replacements and
  vacancy-group merges. Form rows never submit and never set `send_attempted = true`, and resolving
  a `form_ready` row as `sent` writes the same per-job receipts in that transaction.
* **Uncertain resolution and explicit rearm:** the default action on an `uncertain` row is
  **Mark as sent**. Skipping an `uncertain` row without explicit confirmation keeps
  `send_attempted = true` and its send receipts so the role stays permanently deduped. In the UI,
  the secondary button is labelled **"Didn't go out — allow again?"** and requires explicit
  confirmation (`confirm_not_sent: true`), which clears `send_attempted`, removes its receipts by
  `claim_token` (and ledger id), and sets `rearmed_at`.
* **Owner token and 45-minute lease:** every live email runner sets `claim_token` and
  `sending_started_at` when entering `sending`. All final writes condition on `claim_token`.
  Startup and periodic recovery mark **only** `sending` rows older than **45 minutes** as
  `uncertain` (never auto-retried).
* **Planner fairness and transient blocks:** the planner walks the score band with a rotating
  keyset cursor stored on `auto_apply_settings`. A row skipped only because of email capacity
  (`email_budget <= 0`) still advances the cursor so lower-scoring form candidates are reached, and
  the wrap revisits skipped email rows later. Transient rejections (company blocked, daily limit,
  sheet not yet imported) are never persisted; a row in `preparing` that hits a transient block
  stays `preparing` with a defer time (`next_attempt_at`) and is never turned into `skipped`. A
  `dry_run_done` or `skipped` (`send_attempted = false`) row is reconsidered when `rearmed_at` is
  newer than its last attempt, when its score or `source_content_hash` changed (null-safe
  `IS DISTINCT FROM`), or when its `settings_version` differs from the current one.
  `settings_version` is bumped only by a save that changes `min_score`, `manual_score` or
  `channels`: changing `manual_score` alone lets a role left as "very fitting" be planned again,
  while unrelated saves (inbox switch, daily limit, sheet) do not re-run dry runs. Rows planned
  before the column existed (`NULL`) count as older than the current version, so they are
  reconsidered like any other row after a threshold edit.

## Documents

Auto-apply uses the existing preparation pipeline. If no current AI CV + letter exist for the
job, enqueue preparation (`automatic=True`, posting language via
`auto_preparation.document_language`) and set the ledger row to `preparing`; the worker picks
it up again once both documents and their verified PDF renders exist. Never auto-apply with
hand-edited documents, and re-verify input digest, revisions, language, and render IDs at the
send boundary.

## Channels

### Email

* Built inside the row's `try` block with `email.message.EmailMessage`; construction errors
  mark that row `failed`.
* Header inputs (`From`, `Reply-To`, `To`, `Subject`, `Message-ID`, attachment filenames) have
  whitespace and newlines collapsed, and `Subject` is capped at 200 characters.
* `Message-ID` is generated and persisted before contacting SMTP.
* **SMTP errors:** only a category (`auth_failed`, `connect_failed`, `recipient_refused`,
  `sender_refused`, `data_error`, `timeout`, `other`) and the numeric SMTP code are stored in
  `reason` and `log` — server response text is never persisted.

### Web-form reminders (no browser automation in v1)

Auto-apply does **not** open employer pages or run browser sessions in v1. After a form-only
job's tailored CV and cover letter PDFs are ready, the row goes straight to `needs_manual` with
reason `form_ready` in **both** `dry_run` and `live` modes (nothing is sent to the employer and
there is no dry-run distinction). The UI shows it as **"Open to complete"** with its apply link,
and the worker sends an optional digest reminder email (`Radius: N application(s) to complete`)
to `RADIUS_AUTO_APPLY_NOTIFY_TO`. To fill a form with Codex interactively, open the job in Radius
and use the separate interactive **Apply Prep** panel.

## Accepted residual risks

- **Email:** the message is built and serialised (`policy=SMTP`), the SMTP connection is opened and
  authenticated, `MAIL FROM`/`RCPT TO` are validated, and `NOOP` runs outside the database lock
  bounded absolutely by the RCPT deadline; the authorising transaction sets `transaction_timeout`
  first, and the wall clock is re-checked after commit before `server.data(bytes)`.
  Immediately before `DATA`, one shared, short separate read (no locks, no row writes) re-checks
  the full send eligibility from **one consistent snapshot** (a single `REPEATABLE READ READ ONLY`
  transaction, so a commit landing between two lookups is either fully seen or fully unseen; each
  statement is bounded by `SET LOCAL statement_timeout = '5s'`, and a timeout aborts before `DATA`
  with the reason code `recheck_timeout`): the gates (`RADIUS_AUTO_APPLY_LIVE`, `settings.enabled`,
  `settings.mode = 'live'`), that `'email'` is still in `settings.channels`, the row's
  `claim_token`, and the manual job/company blockers — Journey applications for the vacancy group,
  sheet rows (role and active company), other live ledger rows and send receipts, and active
  company blocks — excluding this row's own reservation and its own receipts. If any check fails,
  `DATA` is not sent: SMTP is closed, the receipts are deleted by token and the row returns to
  `ready` with `send_attempted = false` (deferred 5 minutes, not counted as a failed attempt; the
  log names a fixed reason code such as `already_tracked`, and the next authorisation skips the row
  through the normal eligibility rules). No database lock is held across network I/O (E1), so a
  change in the **milliseconds between that read's snapshot and `DATA`** (switching auto-apply off, or the
  applicant saving a Journey application) can still send that one email; this window is accepted.
  A match score crossing `manual_score` during that window is not re-checked; failures before
  `data()` starts retry cleanly with `send_attempted` cleared.
- **Notifications:** a crash right after sending the `form_ready` digest email and before marking
  `notified_at` can send a duplicate reminder after the 15-minute claim lease expires; this is
  accepted so no reminder is missed. Late finalisation after lease expiry is fenced by
  `notify_claim_token`.
- A sender process suspended for longer than the lease (45 min) and then resumed can still finish its
  external email send after recovery marked the row `uncertain`. Its database writes are fenced by the
  claim token. The applicant sees the `uncertain` row and checks.

## Worker, API and UI

`hiring_scraper.app.auto_apply_worker` (compose service `auto-apply-worker`) loops:
import sheet when due → poll read-only IMAP inbox when due (then run due inbox model checks,
see `docs/auto-apply-inbox.md`) → reconcile stale `sending` rows (>45 min, at startup and
periodically) → when `settings.enabled` is true: plan candidates (rotating cursor) → advance
`preparing` rows → execute at most one ready application per cycle with a pause between runs →
send one digest email per cycle for up to 20 un-notified `form_ready` rows (does not require live
mode or `RADIUS_AUTO_APPLY_LIVE`).

`/api/v1/auto-apply`: `GET` settings (including `inbox_enabled`, `settings_version`) +
`live_allowed` + SMTP/notify/inbox/sheet status + counts (never returns SMTP credentials or any
email address — `smtp` returns only `configured`; `notify` returns only the booleans
`configured`, `recipient_configured` and `recipient_owned`);
`PUT` settings (returns 409 for `mode="live"` without `RADIUS_AUTO_APPLY_LIVE=1`);
`POST /sheet/import`; `GET /applications` (ledger + inbox mail timeline + notification status);
`POST /applications/{id}/resolve` (`resolution`, optional `confirm_not_sent`);
`GET /external`; `GET/POST /inbox`; `POST /inbox/{id}/preview` (what a review action would do).

Frontend **Settings → Auto-apply**: fetches settings once on mount, keys activity list fetches
on `(filter, page)` with an `AbortController` so unsaved settings inputs are never reset by
list reloads, defaults uncertain resolution to **Mark as sent**, requires confirmation for
**"Didn't go out — allow again?"**, shows `form_ready` rows as **"Open to complete"**
with the apply link and notification status (`sent` / `skipped` / `pending` / `not configured` /
`failed`), and clearly states that auto-apply does not open or submit web forms in v1.
