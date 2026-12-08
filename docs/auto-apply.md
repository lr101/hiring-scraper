# Auto-apply (v1 spec)

Radius can apply on the applicant's behalf to well-matching jobs, either by email from a
dedicated application mailbox or by having Codex fill and submit an employer/ATS web form.
It is opt-in, starts in **dry-run**, and is built around one invariant:

> **Never apply twice, never apply where the applicant is already active, never auto-apply to
> the very best matches (those stay manual).**

LinkedIn is out of scope for v1 (automating LinkedIn breaks its terms). LinkedIn URLs and
redirects to LinkedIn are always treated as manual (`needs_manual`).

## Settings and server-side live gate (`auto_apply_settings`)

| Field | Default | Meaning |
| --- | --- | --- |
| `enabled` | false | Master switch. Off = the worker only imports the sheet and polls the inbox. |
| `mode` | `dry_run` | `dry_run` plans and fills without ever posting/sending/submitting; `live` sends. |
| `min_score` | 60 | Lowest match score (0–100) that is auto-applied. |
| `manual_score` | 85 | Jobs at or above this score are "very fitting" and left to the applicant. |
| `daily_limit` | 5 | Max live sends (email + form) per UTC day. |
| `channels` | `["email","form"]` | Allowed channels. |
| `sheet_url` | null | Google Sheets link (read-only, "anyone with the link can view"). |
| `sheet_interval_minutes` | 30 | Import interval. |
| `inbox_enabled` | false | Read the application inbox (IMAP) and run the inbox model check. See `docs/auto-apply-inbox.md`. |
| `settings_version` | 1 | Bumped by a save that changes `min_score`, `manual_score` or `channels`; stored on every planned row. |

### Server-side live gates (`RADIUS_AUTO_APPLY_LIVE`, `RADIUS_AUTO_APPLY_LIVE_FORMS`)

Radius endpoints have no app-level authentication; production deployments run behind an OIDC
forward-auth proxy, while Compose binds `0.0.0.0` by default for local convenience. To ensure
an unprotected API cannot trigger real outbound applications unless the operator explicitly
opted in on the server, live sending needs server environment gates (set them on both `app`
and `auto-apply-worker`). Each channel has its own gate:

| Gate | Enables |
| --- | --- |
| `RADIUS_AUTO_APPLY_LIVE=1` | Live mode, which sends **email** only. |
| `RADIUS_AUTO_APPLY_LIVE_FORMS=1` (with `RADIUS_AUTO_APPLY_LIVE=1`) | **Experimental:** live web-form submissions as well. |

* Without `RADIUS_AUTO_APPLY_LIVE=1`, `PUT /api/v1/auto-apply` with `mode="live"` returns
  **409 Conflict**, and the worker leaves live rows untouched (never consuming a live `ready`
  row as `dry_run_done`). Live and dry-run rows are separate; mode is fixed when planned.
* Without `RADIUS_AUTO_APPLY_LIVE_FORMS=1`, form rows are always planned and run as **dry-run**,
  even in live mode (`effective_channel_mode`). Any live form row left from before is never
  prepared, claimed or executed while the gate is off. `GET /api/v1/auto-apply` reports
  `live_forms_allowed`, and Settings says that web forms still run as dry runs.
* Channels still resolve against the real SMTP configuration when live mode is in effect, so a
  form row forced to dry-run keeps its channel instead of previewing email without SMTP.

**Rollout order:**

1. **Dry run** (default): check the planned rows, documents and filled forms.
2. **Live email:** set `RADIUS_AUTO_APPLY_LIVE=1`, configure SMTP, switch to *Live*. Forms keep
   running as dry runs.
3. **Live forms (experimental):** add `RADIUS_AUTO_APPLY_LIVE_FORMS=1` only after email has run
   cleanly; read the residual risks below first.

The inbox has its own switch (`inbox_enabled`, default off). The `RADIUS_APPLY_IMAP_*` variables
alone never start IMAP polling or model calls, and switching it off stops a running poll before
its next model call or effect. Automatic stage changes from employer mail that is not a reply to
an application Radius sent also need `RADIUS_APPLY_IMAP_AUTHSERV_ID` (your provider's
authserv-id, e.g. `mx.google.com`); without it such mail is review only. See
`docs/auto-apply-inbox.md`.

### Mail credentials

The SMTP mailbox comes from environment variables, never from the UI or the database:
`RADIUS_APPLY_SMTP_HOST`, `RADIUS_APPLY_SMTP_PORT` (default 587, STARTTLS; 465 = implicit TLS),
`RADIUS_APPLY_SMTP_USER`, `RADIUS_APPLY_SMTP_PASSWORD` or `RADIUS_APPLY_SMTP_PASSWORD_FILE`,
`RADIUS_APPLY_FROM` (the application address; also used as the contact email in auto-filled
forms). The API reports only whether it is configured and the From address.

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
  * **Stale fetches never publish:** the import reads `sheet_generation` before fetching and
    publishes only if the generation under the publish lock is still the same. Otherwise a newer
    import has published meanwhile and this result is discarded (`discarded: true`).
  * **Live sends require at least one successful import of the currently configured `sheet_url`**,
    whenever a sheet URL is configured.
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
   preparing, form claim, and final authorisation):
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
3. **Role dedupe (permanent):** no `JobApplication` for any job in the vacancy group with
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
     `send_attempted` (something may have left the browser), blocks every role at its company
     until the applicant resolves it. An exact bounce (`needs_manual`, reason `bounced`) proves
     the mail never arrived and releases the company.
   * Company keys: casefold, strip accents, drop legal suffixes (`gmbh, ag, se, kg, co, mbh,
     inc, ltd, llc, plc, ug, e.v., group, holding`), drop punctuation; names containing `/`, `|`,
     ` & ` or parentheses yield multiple keys (`nordsol / AuWerk r.e.` → `{auwerk re, nordsol}`).
5. Daily limit not reached (live mode only), and if `sheet_url` is configured, at least one
   successful import of that URL has completed.

### Re-authorisation at the send boundary

Before any live send begins — **before SMTP transmission (`DATA`) for email, and before the
browser opens any page for a live form session** — inside a `synchronous_commit = on` transaction
following the strict lock order (`auto_apply_authorise` advisory lock → settings row → ledger
rows → `job_applications` rows):

* For live email, the message is built and serialised to bytes (`message.as_bytes(policy=SMTP)`),
  the SMTP connection is opened and authenticated, and `MAIL FROM` and `RCPT TO` run with their
  reply codes checked **before** the authorising transaction starts. A 30 s deadline is computed
  when `RCPT TO` succeeds. `NOOP` runs **before** opening the authorising transaction (never under
  the database lock) with the absolute deadline and monotonic clock passed into `_smtp_noop_check`:
  its socket timeout is bounded by the remaining time, and after the reply arrives or an exception
  is raised the deadline is checked **first** so any expiry classifies as `timeout` regardless of
  the reply or exception (only within the deadline is a non-250 reply classified as
  `connect_failed`). Next, the authorising transaction opens and checks out its database connection
  **first**, then immediately before the first `SET LOCAL` computes the remaining time: if under
  1 s remains, it rolls back and takes the timeout path (`RSET` best effort, close, retry with
  `send_attempted = false`); otherwise `SET LOCAL transaction_timeout` is executed as the **first**
  statement (PostgreSQL 17, rounded down in ms, with `lock_timeout` and `statement_timeout` set to
  the same value; SQLSTATE `25P04` maps to `timeout` like `55P03`/`57014`). The authorising
  transaction's commit/exit sits inside the `data_started = false` pre-DATA region, and Radius
  re-checks the wall clock **after commit, before `DATA`**: if the deadline has passed or a commit
  exception occurs (for example a lost commit acknowledgement), `DATA` is not called, SMTP closes
  (`RSET` best effort), and a new transaction resets the row to `ready` with `send_attempted =
  false` **only if** it is still `sending` with our `claim_token` (otherwise the commit never
  happened and the existing retry path applies). After the `sending` commit and clock check, the
  only network call is `server.data(bytes)`; once `data()` has started, any exception or non-250
  reply becomes `uncertain`.

* Re-verify `RADIUS_AUTO_APPLY_LIVE=1` (and `RADIUS_AUTO_APPLY_LIVE_FORMS=1` for a form row),
  `settings.enabled`, `settings.mode == 'live'`, and that the row's channel is still allowed.
  Selecting the next `ready` row already takes the `auto_apply_authorise` advisory lock first
  (E1 order).
* Re-run all eligibility checks using the unified `resolve_channel(job, settings, smtp_configured)`
  and recompute `company_keys`. Any mismatch against the reservation marks the row `skipped`
  (`target_changed`) with no send attempted and returns it to planning.
* Recompute the prepared documents' input digest, revisions, language, and render ID. Stale
  checks fail closed: a missing fresh digest or missing render ID sends the row back to
  `preparing` (no send attempted).
* Commit `state = 'sending'`, `send_attempted = true`, `claim_token`, and `sending_started_at`
  synchronously before any external I/O or browser start.

## Ledger, ownership lease, and `send_attempted` (`auto_applications`)

Key columns: `id, profile_id, job_id, vacancy_key, company_keys, channel, target, mode, state,
reason, attempts, next_attempt_at, claim_token (uuid), sending_started_at, send_attempted (bool),
rearmed_at, planned_score, planned_content_hash, message_id, documents, log, screenshot,
created_at, updated_at, sent_at`.

States: `queued → preparing → ready → sending → sent` (live) or `→ dry_run_done`;
terminal `needs_manual`, `failed`, `skipped`, `uncertain`.

* **`send_attempted` and live form outcomes:** set to `true` in the exact same synchronous commit
  that sets `state = 'sending'` (before SMTP send or before the browser opens any page). The
  unique partial index enforces uniqueness on `(profile_id, vacancy_key)` where
  `mode = 'live' AND (state <> 'skipped' OR send_attempted)`. For a live form session, the
  browser counts outgoing non-GET requests:
  * **Confirmation detected** → `sent`.
  * **The route eligibility hold rejected the first submitting request** (carried explicitly as
    `first_request_rejected` from the route hold only, never set by a pre-click refusal and never
    inferred from `non_get_requests == 0`) → `needs_manual` (`eligibility_changed`) with
    `send_attempted` **kept `true`**.
  * **Zero non-GET requests, zero WebSockets, and not a first-request route-hold rejection**
    (including a pre-click `eligibility_changed` refusal where no click and no request happened) →
    nothing could have been submitted; the row returns to `ready` (retry with backoff) or
    `needs_manual`, clearing `send_attempted` in the same claim-token-fenced write (the only
    automatic clearing of `send_attempted`).
  * **The pre-submit re-check failed after requests already left** (`eligibility_changed`,
    `non_get_requests > 0`) → `needs_manual`; `send_attempted` stays set.
  * **The session stopped with nothing submitted, but a WebSocket had left** → `needs_manual`
    with `send_attempted` kept.
  * **Any non-GET request left the browser without clear confirmation** → `uncertain`.
* **Uncertain resolution and explicit rearm:** the default action on an `uncertain` row is
  **Mark as sent**. Skipping an `uncertain` row without explicit confirmation keeps
  `send_attempted = true` so the role stays permanently deduped. In the UI, the secondary button
  is labelled **"Didn't go out — allow again?"** and requires explicit confirmation
  (`confirm_not_sent: true`), which clears `send_attempted` and sets `rearmed_at`.
* **Owner token and 45-minute lease:** every live runner sets `claim_token` and
  `sending_started_at` when entering `sending` (above `AGENT_SECONDS` = 25 min plus startup). A
  live form session verifies its `claim_token` is still current before every tool call and stops
  if the token is gone. All final writes condition on `claim_token`. Startup and periodic
  recovery mark **only** `sending` rows older than **45 minutes** as `uncertain` (never
  auto-retried).
* **Planner fairness and transient blocks:** the planner walks the score band with a rotating
  keyset cursor stored on `auto_apply_settings`. Transient rejections (company blocked, daily
  limit, sheet not yet imported) are never persisted; a row in `preparing` that hits a transient
  block stays `preparing` with a defer time (`next_attempt_at`) and is never turned into
  `skipped`. A `dry_run_done` or `skipped` (`send_attempted = false`) row is reconsidered when
  `rearmed_at` is newer than its last attempt, when its score or `source_content_hash`
  changed (null-safe `IS DISTINCT FROM`), or when its `settings_version` differs from the
  current one. `settings_version` is bumped only by a save that changes `min_score`,
  `manual_score` or `channels`: changing `manual_score` alone lets a role left as "very fitting"
  be planned again, while unrelated saves (inbox switch, daily limit, sheet) do not re-run dry
  runs. Rows planned before the column existed (`NULL`) count as older than the current
  version, so they are reconsidered like any other row after a threshold edit.

## Documents

Auto-apply uses the existing preparation pipeline. If no current AI CV + letter exist for the
job, enqueue preparation (`automatic=True`, posting language via
`auto_preparation.document_language`) and set the ledger row to `preparing`; the worker picks
it up again once both documents and their verified PDF renders exist. Never auto-apply with
hand-edited documents, and re-verify input digest, revisions, language, and render IDs at the
send boundary.

## Channels and autonomous browser safety

### Email

* Built inside the row's `try` block with `email.message.EmailMessage`; construction errors
  mark that row `failed`.
* Header inputs (`From`, `Reply-To`, `To`, `Subject`, `Message-ID`, attachment filenames) have
  whitespace and newlines collapsed, and `Subject` is capped at 200 characters.
* `Message-ID` is generated and persisted before contacting SMTP.
* **SMTP errors:** only a category (`auth_failed`, `connect_failed`, `recipient_refused`,
  `sender_refused`, `data_error`, `timeout`, `other`) and the numeric SMTP code are stored in
  `reason` and `log` — server response text is never persisted.

### Autonomous form sessions

Autonomous form sessions reuse `apply_session` inside the worker process (no viewer, no
WebSocket), while interactive user sessions remain unchanged:

* **Pre-authorisation `no_post`, always-armed route hold, one-submission allowance, and dry-run policy:** every
  autonomous session — including an authorised live session — starts with posting held (`no_post`)
  and `submission_consumed = false`.
  In `dry_run` or unauthorised `no_post`, the browser aborts every non-GET request, every request
  with a body, every GET-form submission, every post-initial main-frame document navigation, and
  every `fetch`/XHR request issued after the initial load (any method; a GET one ends the dry run
  as `dry_run_done`, `would submit (GET fetch/XHR)`),
  disables `navigator.sendBeacon` and `navigator.serviceWorker.register`, and blocks service workers
  (`service_workers='block'`). A blocked non-GET request ends dry-run as `stopped at step N (would
  need to post)` only when it is attributable to advancing the application (a navigation request, or
  a fetch/XHR to the form frame's host or form `action` host within 3 seconds of a click or key
  press); analytics, beacons, and third-party non-GET subresources are silently aborted and counted.
  In an authorised live session, **at most one possibly submitting request may be forwarded per
  session**: the route eligibility hold is **always armed** (the pre-click check in
  `submit_application` stays as an extra early stop, never sets `post_allowed`, and never skips the
  route hold). The first possibly submitting request to the reserved destination (including an
  autosave POST or a post-initial main-frame navigation) pauses in `_route` to run the eligibility
  re-check (a short transaction in E1 lock order on a worker thread with a 10 s timeout). After the
  await returns — and before consuming the slot or fetching, as well as before every redirect-hop
  fetch — Radius re-checks that the session is neither terminal nor closing; if it is, the request
  is aborted without consuming `submission_consumed`. If the check passes and the session is still
  active, `submission_consumed` is set **before** forwarding and the request continues; if it fails
  or times out, the request is aborted, `first_request_rejected` is set (only the route hold ever
  sets this flag), and the session ends as `needs_manual` (`eligibility_changed`) keeping
  `send_attempted = true`. Any later possibly submitting request — a reload, a history navigation, a
  replay, a redirect hop, or a second POST — is aborted (`submission_already_consumed`), ending
  `uncertain` if the first request may have reached the server (otherwise `needs_manual`).
  **Every stop path is terminal before it awaits anything:** off-destination, replay
  (`submission_already_consumed`), eligibility failure, egress blocks, cross-origin redirects,
  WebSockets and dry-run GET-navigation stops set the terminal flags synchronously, before
  `route.abort()` or any other await. A pending eligibility hold that resumes during such an await
  therefore sees a terminal session and aborts its request without consuming the slot.
  **Multi-page portals go to manual in live forms** (as do portals that require autosave + submit,
  multi-step POSTs, or post-submit redirect hops); that is accepted.
* **Identity-based initial load and unified classification:**
  * **Initial load:** tracked by request identity only (no URL comparison, no "until commit"
    heuristic). The first main-frame document request is recorded as the very first action of the
    route handler, before any await. A later request is part of the initial load only if its
    `redirected_from` chain reaches that exact Playwright `Request` object. The exemption closes
    permanently when the initial `page.goto()` returns or raises; after that no request is exempt,
    including one reached through a fragment-only redirect (`302` to `#anchor`). Every other
    main-frame document request is classified as a navigation under the rules below.
  * **Start-URL redirects (one path, no fallback):** Playwright never routes the next hop of a
    redirect (neither after `route.continue_()` nor after a fulfilled 3xx), so `redirected_from`
    cannot link routed hops. Before the initial `goto`, Radius therefore follows the start URL's
    redirect chain itself with the browser context's request client (GET, `max_redirects=0`,
    shared cookie jar). `goto` then opens the final URL, so the page keeps its real URL and origin,
    and the recorded initial request is fulfilled with that final response without a second
    fetch.
    * **Egress check before every GET, the first included:** the URL is parsed, its scheme
      lowercased and required to be `http` or `https`, a hostname must be present (and no user
      info), and the same LinkedIn and public-host check `_route` uses runs through one shared
      function. Every other scheme test in the session also uses the parsed, lowercased scheme
      (never a case-sensitive prefix test), so `HTTP://10.0.0.5/` is blocked like
      `http://10.0.0.5/`.
    * **Ambiguous paths stop the chain:** before every GET, the first included, a URL whose path
      is ambiguous ends the chain (`redirect_chain_failed`, guard code
      `redirect_path_ambiguous`). A path is ambiguous when any segment is `.` or `..` after
      case-insensitive decoding of `%2e` (`/sub/../apply`, `/sub/%2E%2e/apply`), or when it
      contains a backslash, `%2f`, `%5c` or `%00`. Radius does not try to replicate the client's
      normalisation, so a redirect to a dot-segment spelling of an already-requested URL is never
      requested. The check runs on the resolved URL: `urljoin` already removes literal dot
      segments from a relative `Location` (`../de/apply` stays allowed), while an absolute
      `Location` and `%2e%2e` keep them and stop.
    * **No repeats, short chain:** at most 5 GETs. Radius tracks the fragment-free canonical URLs
      it already requested (lowercased scheme and host, default port dropped). Each redirect
      response is checked in this order: an invalid or missing target ends the chain
      (`redirect_chain_failed`); then an ambiguous path (`redirect_chain_failed`); then a target
      that leads back to an already-requested URL, including a `302` to a bare `#anchor`, stops
      the chain without requesting it again (`redirect_loop`, even when the 5-GET cap is reached
      at the same time); only then does a new target past the cap end it
      (`redirect_chain_failed`, guard code `too_many_redirects`).
    * **Non-ASCII characters and spaces stop the chain:** before every GET, the first included, a
      URL whose path or query contains a non-ASCII character or a literal space is ambiguous
      (the client may encode it differently) and ends the chain (`redirect_chain_failed`, guard
      code `redirect_path_ambiguous`). Percent-encoded forms (`%C3%BC`, `%20`) stay allowed; the
      fragment is not checked.
    * **Control characters are invalid:** a `Location` that contains an ASCII control character
      (`\x00`–`\x1f`, `\x7f`) after stripping leading and trailing ASCII whitespace is invalid
      and is judged before it is parsed or joined (`redirect_chain_failed`, guard code
      `redirect_target_invalid`), so `urlsplit` can never silently drop a tab or newline. The start
      URL itself gets the same check before the first GET (`redirect_chain_failed`, guard code
      `start_url_invalid`).
    * **Invalid or missing redirect targets are terminal:** a 3xx whose `Location` is missing,
      empty or whitespace-only, contains a control character, that `urljoin`/`urlsplit` rejects,
      or that has no hostname after resolution ends the chain (`redirect_chain_failed`, guard code
      `redirect_target_invalid`); it is never read as the final response.
    * **Start URLs with redirect loops or failing chains go to manual handling.** If resolving
      fails for any reason (a loop, more than 5 GETs, an ambiguous path, an invalid redirect
      target, a failed or timed-out GET, an unreadable or over-10 MB final response), the session
      ends before `goto`: `needs_manual` with `redirect_loop` or `redirect_chain_failed`
      (`dry_run_done` with the same reason in a dry run). Any exception once the first GET was
      attempted is the same terminal `redirect_chain_failed` outcome (guard code
      `redirect_chain_error`), never a transient error, so the worker never retries the start GET;
      an exception before the first GET is attempted stays transient, as before. A GET is never
      retried, and the route handler never follows the initial load's redirects itself: the
      initial request is fulfilled only from a successful prefetch, and any other request that
      counts as the initial load is aborted (`redirect_chain_failed`).
  * **Network-boundary guarantee (`_route` and every redirect hop):** one shared classifier and gate
    handles both direct requests and `max_redirects=0` redirect hops. After the initial load,
    **every** main-frame document request to the reserved destination counts as *possibly
    submitting* — with or without a query string, including reloads, history navigations, and every
    redirect hop — alongside all non-GET requests, requests with a body, and GET-form submissions.
    After the initial-load exemption closes (`goto` returned or raised), every request whose
    Playwright resource type is `fetch` or `xhr` is possibly submitting too, **whatever its method
    and host**, both as a direct request and as a redirect hop. It passes the same gates as any
    possible submission: the off-destination stop, the eligibility hold, the one-submission
    allowance and the request count in live, and `dry_run_done` (`would submit (GET fetch/XHR)`,
    guard code `dry_run_get_fetch_blocked`) for a GET one in a dry run (a non-GET one keeps the
    attributable-POST rule above). A `fetch`/XHR issued while the initial `goto` is still pending
    is not affected.
    Main-frame navigations to other hosts (and any off-destination possibly submitting request) are
    aborted before connecting: dry-run → `dry_run_done` (`would submit (GET navigation)`), live →
    `needs_manual` (`off_destination_submit`, or `uncertain` if a submission already left).
  * **Init-script helper (early dry-run stop only):** a `window` **capture-phase** `submit`
    listener plus `form.submit()` / `form.requestSubmit()` wrappers use native IDL semantics
    (`form.method`, and `submitter.formMethod` only when the submitter has the `formmethod`
    attribute and the IDL value is non-empty) to stop dry-run GET forms early as `dry_run_done`
    (`would submit (GET form)`). The page-visible binding can never make a request less restricted;
    it can only add an earlier dry-run stop.
* **WebSockets are blocked in every autonomous session, live included.** `route_web_socket` is
  registered before any page exists and closes each socket without connecting. A portal that
  opens a WebSocket ends the session as `needs_manual` (`websocket_required`), or `uncertain`
  when a live non-GET request already left.
* **Live egress:** in a live session every possibly submitting request (any non-GET request, any
  request with a body, any GET-form submission, any post-initial main-frame document navigation,
  and any `fetch`/XHR after the initial load)
  may go only to the reserved destination: the exact reserved host, or its registrable domain when
  the host is not a multi-tenant ATS. Any off-destination possibly submitting request is aborted
  before connecting and ends the session (`off_destination_submit`).
* **Redirects:** every routed http(s) request (documents, XHR/fetch and every GET subresource:
  images, fonts, stylesheets, scripts) is fetched with `route.fetch(max_redirects=0)` and each
  hop is re-checked before connecting. `route.continue_()` is never used for them: the pinned
  Playwright does not call the route handler again for the redirect hops of a continued request
  (nor for a fulfilled 3xx), so those hops would go unchecked.
  * A subresource (any non-document request) whose redirect hop changes origin is aborted so the
    resource does not load; same-origin subresource hops are still followed with the per-hop
    check.
  * A plain GET sub-frame document navigation keeps the synthetic redirect page, so the browser
    issues the next hop as a fresh navigation with its own cookie policy (`<meta name="referrer"
    content="no-referrer">` suppresses `Referer` on cross-origin hops). The initial main-frame
    request never gets a synthetic redirect page and is never fetched in the route handler (see
    start-URL redirects above); every later
    main-frame navigation is possibly submitting and is followed in the handler.
  * `Referer`, `Authorization`, `Proxy-Authorization` and `Cookie` headers from the original
    request are never forwarded to a different origin: cross-origin hop headers are built fresh,
    and Chromium attaches target-origin cookies on document navigations.
  * A request that carries a body, is non-GET, or carries `Authorization` /
    `Proxy-Authorization` is never rewritten. A cross-origin 3xx on such a request is aborted
    and ends the session (`cross_origin_redirect`: `needs_manual`, or `uncertain` if a non-GET
    already left). A same-origin 307/308 is followed here with the hop check and still needs an
    allowed post destination; credential headers are never carried across origins.
* **Bounded responses:** downloads are disabled (`accept_downloads=False`). Media
  (`media` resource type) and event streams (`eventsource`) are aborted outright; a form needs
  neither. A response whose `Content-Length` is over 10 MB is aborted before its body is read,
  and one without a `Content-Length` is aborted when the fetched body is over 10 MB (Playwright's
  `route.fetch` buffers the body, so that check runs after the fetch).
* **Live submit is one guarded click:** `submit_application` takes no free element ref. The
  session locates the single visible final-submit control (`is_final_submit` true) inside the
  currently filled form, verifies BOTH the frame holding the form and the form's resolved
  `action` URL against the reserved target host (equal host or same registrable domain, from the
  Public Suffix List including private suffixes via the pinned `publicsuffixlist` package with no
  network fetch, so `acme.github.io` and `other.github.io` differ; **exact
  host match required** on multi-tenant ATS domains such as `myworkdayjobs.com`, `workday.com`,
  `greenhouse.io`, `lever.co`, `personio.de/com`, `softgarden.io/de`, `dvinci-easy.com`,
  `smartrecruiters.com`, `successfactors.*`, `recruitee.com`, `join.com`, `workable.com`,
  `ashbyhq.com`), checks that the page/frame is not a login/account-creation page and that no
  non-required or forbidden consents are ticked, and dispatches **exactly one** click with no
  retry fallback.
* **Eligibility re-check right before the click (plus armed route hold):** immediately before the
  guarded click a short transaction runs in the E1 lock order (advisory lock → settings → ledger
  row → `job_applications`) as an extra early stop. It re-checks both server gates, the settings
  (enabled, live, channel), the score band including `manual_score`, role and company dedupe, and
  that this session still owns the claim token. Anything but a clean pass (including a database
  error) means **no click**: the outcome is `needs_manual` with reason `eligibility_changed`
  (`first_request_rejected` stays `false`), and `send_attempted` stays set only if a request
  already left. Even when this pre-click check passes, it never sets `post_allowed` or disarms the
  route hold: the first possibly submitting request in `_route` still runs the eligibility hold.
* **Confirmation detection:** the diff is computed only within the frame that held the form.
  Before the click, the form's parent and its ancestors are tagged; afterwards the region is the
  nearest tagged container that is still attached (the form's container when the form survives,
  so a message added next to it counts; the nearest surviving ancestor when the form was
  replaced), or the frame body when none survives (the frame navigated). Text from other frames,
  and from parts of the frame outside that container, is ignored; a detached form frame has no
  region (so a live non-GET makes it `uncertain`). Lines already on screen before the click do
  not count. Within
  it, `sent` needs application-specific wording (application / Bewerbung / candidatura together
  with a success verb) that is new. The region is rejected when it also contains error or
  negation wording (`unsuccessful`, `nicht erfolgreich`, `could not`, `konnte nicht`, `error`,
  `Fehler`, `failed`, `fehlgeschlagen`, `try again`, `required`, `Pflichtfeld`, `invalid`,
  `ungültig`, `no se pudo`) or only a document-level success ("Document successfully
  submitted"). Anything else after a non-GET left is `uncertain`.
* **Blocked hosts and diagnostics:** each hop is checked against canonicalised hostnames
  (lowercase, trailing dot stripped, IDNA-encoded) for public hosts and LinkedIn
  (`linkedin.com`, `lnkd.in`, and subdomains) **before connecting**. Any hit closes the session
  immediately (`needs_manual` if zero non-GET requests left, otherwise `uncertain`). Guard
  messages and browser exceptions in autonomous sessions log only a fixed reason code and the
  canonical hostname (`post_destination_blocked: host`, `tool_error`, `submit_click_error`,
  `page_load_incomplete`, the exception type name): never page text, exception text, a URL path
  or a query. The tool bridge returns fixed error codes to the agent (`timeout: …`,
  `tool_error: …`), never the exception text (Playwright messages can quote page content), and
  every `ToolRefused` refusal returned to the agent uses a fixed refusal code plus fixed English
  text, never page-derived labels such as consent checkbox text.

## Accepted residual risks

- **Email:** the message is built and serialised (`policy=SMTP`), the SMTP connection is opened and
  authenticated, `MAIL FROM`/`RCPT TO` are validated, and `NOOP` runs outside the database lock
  bounded absolutely by the RCPT deadline; the authorising transaction sets `transaction_timeout`
  first, and the wall clock is re-checked after commit before `server.data(bytes)`. A
  match score crossing `manual_score` or an applicant saving an application at the same company
  during that `DATA` exchange is still possible; failures before `data()` starts retry cleanly with
  `send_attempted` cleared.
- **Forms:** each live session has a single submission allowance (`submission_consumed`).
  Eligibility is checked before the first possibly submitting request (including autosave) and
  again right before the single submit click (a pre-click refusal with zero requests returns
  `first_request_rejected = false` and clears `send_attempted`). Portals that need multiple
  possibly submitting requests (autosave + submit, multi-step POSTs, or post-submit query-string
  redirects) end `needs_manual`/`uncertain` and are resolved by the applicant.
- **Forms:** start URLs with redirect loops or failing redirect chains go to manual handling
  (`needs_manual`, `redirect_loop` / `redirect_chain_failed`) before the browser loads any page;
  a portal whose redirect chain fails only transiently is not retried automatically. A portal
  that redirects through an ambiguous path (dot segments, `%2e`, a backslash, `%2f`, `%5c` or
  `%00`, or a non-ASCII character or literal space in the path or query), whose start URL or
  `Location` contains a control character, or that sends a 3xx without a usable `Location` also
  goes to manual handling, even if a browser would have reached the form.
- **Forms (known limit):** every `fetch`/XHR request after the first load counts as possibly
  submitting, whatever its method. Portals that load data with `fetch`/XHR after the first load
  (search widgets, lazy-loaded questions, analytics) end a dry run early as `dry_run_done`
  (`would submit (GET fetch/XHR)`), and in live they use the single submission allowance, so a
  later submission ends `needs_manual`/`uncertain`. Live forms stay experimental behind
  `RADIUS_AUTO_APPLY_LIVE_FORMS`.
- **Forms:** confirmation wording is heuristic. A portal that confirms with unusual wording ends
  `uncertain` (safe default: the role and the company stay blocked until resolved), and a
  portal that shows a success phrase for something else could be read as `sent`.
- A sender process suspended for longer than the lease (45 min) and then resumed can still finish its
  external send after recovery marked the row `uncertain`. Its database writes are fenced by the
  claim token. The applicant sees the `uncertain` row and checks.
- DNS rebinding between the check and the connection (same as interactive sessions); deployment-level
  egress filtering is recommended if untrusted ATS targets need network isolation.

## Worker, API and UI

`hiring_scraper.app.auto_apply_worker` (compose service `auto-apply-worker`) loops:
import sheet when due → poll read-only IMAP inbox when due (then run due inbox model checks,
see `docs/auto-apply-inbox.md`) → reconcile stale `sending` rows
(>45 min, at startup and periodically) → plan candidates (rotating cursor) → advance `preparing`
rows → send at most one application per cycle with a pause between sends.

`/api/v1/auto-apply`: `GET` settings (including `inbox_enabled`, `settings_version`) +
`live_allowed` + `live_forms_allowed` + SMTP/inbox/sheet status + counts;
`PUT` settings (returns 409 for `mode="live"` without `RADIUS_AUTO_APPLY_LIVE=1`);
`POST /sheet/import`; `GET /applications` (ledger + inbox mail timeline);
`POST /applications/{id}/resolve` (`resolution`, optional `confirm_not_sent`);
`GET /external`; `GET/POST /inbox`; `POST /inbox/{id}/preview` (what a review action would do).

Frontend **Settings → Auto-apply**: fetches settings once on mount, keys activity list fetches
on `(filter, page)` with an `AbortController` so unsaved settings inputs are never reset by
list reloads, defaults uncertain resolution to **Mark as sent**, and requires confirmation for
**"Didn't go out — allow again?"**. It has the **Read employer replies** switch
(`inbox_enabled`) and, in live mode without the forms gate, says that web forms still run as
dry runs.
