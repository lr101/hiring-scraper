# Auto-apply

Auto-apply submits email and website applications for well-matching jobs, with a shared maximum
of **25 live attempts per UTC day**. It is opt-in: it starts **disabled** and in **dry run**. Website
automation has a separate opt-in for submission, account creation and required terms/privacy consent. The workspace
and settings live in the dedicated **Auto-apply** section (`/auto-apply`). Code: `app/auto_apply.py` (core), `app/auto_apply_api.py` (API),
`app/auto_apply_worker.py` (service `auto-apply-worker`), `auto_apply_sheet.py` (sheet parsing).
The read-only inbox is described in [auto-apply-inbox.md](auto-apply-inbox.md).

## Hard rules

1. **Never send the same application twice.** Before SMTP `DATA`, a per-job send receipt
   (`auto_apply_send_receipts`, one row per job of the vacancy group) and `send_attempted` are
   committed. Receipts have no profile key and closed-job cleanup keeps receipted jobs, so they
   survive profile deletion and pruning. A unique index allows one live ledger row per vacancy.
   Deleting the profile also switches auto-apply off and back to dry run.
2. **Never apply to the same company twice within 15 days.** A job is permanently skipped when it
   (or its vacancy group) is in Journey with any stage other than `new`, appears in your sheet, or
   has already been sent. For a *different* job at the same company, Radius blocks applying while an
   active engagement is open (`open`, `in_gots_hand`, `interview`, `accepted`, sheet `planned` /
   `interview` / `accepted`, or an in-flight / `uncertain` ledger row) and for **15 days** after any
   earlier application to that company (whether waiting for a reply, sent, or rejected). Once 15 days
   have passed since the last application and no active engagement remains, applying to a different
   role at that company is allowed again. Interactive Apply Prep enforces the same 15-day company
   limit as well. Scores at or above `manual_score` (85) are left to you; only `min_score` (60) to
   84 is planned.
3. **Nothing reaches an employer** unless `enabled`, `mode = 'live'` **and** the server
   environment sets `RADIUS_AUTO_APPLY_LIVE=1`. Without the variable, `PUT mode=live` returns 409
   and the worker leaves live rows untouched.
4. **Sheet notes are never stored, logged or returned.** The parser drops every column it does not
   recognise, including `Notes / Salary`.
5. **Website automation is separately authorised.** Without `form_automation`, website jobs become
   `needs_manual` / `form_ready` ("Open to complete") plus an optional reminder. With it, live mode
   uses a worker-owned Chromium session to complete and submit the application. Interactive Apply
   Prep on a job page keeps its review-only guards.

A false "needs manual" or "skipped" is always acceptable; a duplicate application is not.

## Pipeline

Each worker cycle (back to back while there is work, every 10 s when idle):

1. **Sheet import** when due (also while auto-apply is off).
2. **Inbox poll** when switched on and due (every 5 minutes).
3. **Reconcile:** `sending` rows older than 45 minutes become `uncertain`.
4. When enabled: **plan**, **prepare**, **submit** at most one email or website application (in a dedicated
   bounded sender thread so long website runs never stall sheet imports, inbox polling or digests; 30 s pause
   after a submission), and send a **batched update digest** when the digest interval (default 12 h) is due.

### Eligibility

`check_eligibility()` is the single rule set. The planner, the preparer and both pre-send
re-checks call it. A job must be active, unexpired, not on LinkedIn, freshly scored
(current `score_version`, no pending rematch), eligible (never `match_tier = 'unlikely'`,
`eligible = false`, or unverified language/work-authorization gates) and inside the score band.
It must also pass the duplicate and activity rules above. For live email it also needs a fresh sheet
and room under the daily limit. Autonomous websites pass the same sheet and daily-limit checks. Live `sending`,
`sent` and `uncertain` attempts across both channels consume the shared budget; the maximum and
default daily limit is 25. Existing lower configured limits are preserved during upgrade.

### Approval queue and circuit breaker

* **Approval queue (`require_approval`):** Optional setting (default off). When enabled, prepared live
  applications pause in `awaiting_approval` instead of sending immediately. Approving pins the exact
  document versions, renders, and target (`POST /api/v1/auto-apply/applications/{id}/approve`) and moves
  the row to `ready` for the worker to send through every normal live gate and receipt boundary.
  Hand-edited documents are allowed only through explicit approval; any post-approval change invalidates
  the approval back to `awaiting_approval`. Disabling `require_approval` never silently sends already-waiting rows.
* **Circuit breaker:** Three consecutive live bounced emails or three consecutive live `uncertain`
  submissions pause future live sends while keeping inbox polling, sheet imports and digests active.
  Inspect the cause and call `POST /api/v1/auto-apply/resume` (or **Resume sending** in Settings) to continue.

Reasons that clear by themselves (`daily_limit_reached`, `sheet_stale`, `smtp_not_configured`,
stale matches, active company blocks and the 15-day `company_cooldown`) defer a row. Any other
reason skips it.

### Channels

`resolve_channel()` picks exactly one channel:

* **email** if the description names exactly one address *with application wording in the same,
  non-negated clause* ("Bewerbungen an …", "send your application to …") and SMTP is configured.
  Addresses glued to surrounding text, without a known registrable domain, placeholders
  (`example.com`) and `noreply`/privacy mailboxes never count. The job's `application_email`
  metadata counts only with the same evidence in the text.
* **form** if the job (or its `apply_url`) is a public http(s) link.
* otherwise `needs_manual` (`ambiguous_channel`).

### Planning and preparation

The planner walks the score band (highest first) with a rotating cursor and keeps at most five
rows in flight per mode. Each planned row records its channel, target, vacancy key and company
keys. Preparation queues the normal AI document preparation (`cv` → `letter` → `review`) in the job's
unambiguous language, waits for `review` completion and both PDFs to pass strict readability, page-limit,
and layout checks (with zero high-severity grounding findings or fallback drafts), then moves email and
opted-in website rows to `awaiting_approval` (when `require_approval` is on) or `ready`; other form rows
become `form_ready`. Missing base CVs in the posting's language, ambiguous languages, single-PDF email
instructions, fallback drafts, or strict PDF/finding failures route to `needs_manual`. Hand-edited
documents route to `needs_manual` unless `require_approval` is enabled (in which case they wait in
`awaiting_approval` for explicit human sign-off). When ChatGPT is unavailable the row waits without using
up an attempt.

### Sending an email (live)

1. Under the authorise lock: re-check gates, eligibility, target and document freshness; build the
   message (CV and cover letter PDFs, plain-text body from the letter); persist the `Message-ID`.
2. Outside any lock: SMTP connect, STARTTLS (or implicit TLS on 465), one AUTH attempt
   (PLAIN, else LOGIN), `MAIL FROM`, `RCPT TO`. Plain socket timeouts (30 s) bound each step.
3. Under the authorise lock: re-check everything again, then commit `sending`,
   `send_attempted = true`, a claim token and the receipts. No network I/O happens while the
   lock is held.
4. One read-only snapshot re-check (gates, our claim, eligibility), then `DATA`.

Outcomes:

* Failure **before `DATA`** → delete the receipts by claim token, back to `ready`, retry after
  10 min, 1 h, 6 h; `failed` after three attempts. A change found by the last re-check defers the
  row 5 minutes. The next attempt then usually skips it.
* Any error **once `DATA` started** → `uncertain`. It is never retried. You check your sent mail
  and resolve it.
* Success → `sent`, Journey stage `automated_application` (only over an untouched row) and one
  `applied` momentum event. Outside any lock, Radius then makes a best-effort IMAP `APPEND`
  (with `\Seen`) so the sent application appears in your mailbox's Sent folder (e.g. GMX
  `Gesendet` / `Sent`). This runs automatically when `RADIUS_APPLY_IMAP_HOST` is configured
  (except Gmail/Outlook, whose SMTP servers already store sent copies) or when
  `RADIUS_APPLY_SMTP_HOST` is a GMX host (`mail.gmx.net` / `mail.gmx.com`, inferring
  `imap.gmx.net` / `imap.gmx.com` on port 993 with the SMTP credentials). The target folder is
  auto-detected via IMAP `\Sent` (falling back to common names like `Gesendet` / `Sent`) unless
  `RADIUS_APPLY_IMAP_SENT_FOLDER` is set. Set `RADIUS_APPLY_SAVE_SENT=0` to disable, or `1` to
  force it on. An IMAP error is logged on the ledger row without changing the `sent` state.

Dry run builds the same message and stops: the row becomes `dry_run_done` and SMTP is never contacted.
Once you switch to **Live** mode (with `enabled`, `mode = 'live'`, and `RADIUS_AUTO_APPLY_LIVE=1`), you can
queue all eligible dry-run applications in live mode at once via **Rerun dry-run in live**
(`POST /api/v1/auto-apply/rerun-dry-run`). Every row is re-checked through `check_eligibility()` (including
the 15-day same-company cooldown, daily cap, and never-apply-twice receipts) and dry-run history stays intact.

### Completing a website (live)

Enable **Website applications**, then **Allow automatic website submission, required account creation,
and required terms / privacy consent** in Settings. Connect ChatGPT, enable auto-apply, select Live,
and permit live submissions with `RADIUS_AUTO_APPLY_LIVE=1`. Select a daily limit up to 25.

The worker rechecks eligibility and document freshness, then commits `sending`, `send_attempted`
and vacancy-wide receipts **before opening the browser**, releasing its database lock before network
work. The browser navigates to the ATS, fills supported fields from saved applicant facts, uploads
the verified PDFs, creates/logs into necessary accounts and accepts application terms and privacy
consent. Optional newsletters, talent pools and marketing are not authorised. Each browser mutation
rechecks the live gate, website opt-in, claim, eligibility and documents.

Account passwords are generated and reused per exact site origin and applicant email, stored in
mode-0600 files in `RADIUS_AUTO_APPLY_ACCOUNTS_DIR`. Compose stores these in the persistent
`radius_codex` volume; local development defaults to `RADIUS_CODEX_STATE_DIR/application-accounts`
or `data/application-accounts`. Keep that directory private and backed up. Passwords are filled by
the server without exposing them to the model, activity logs or API. An existing account with an
unknown password is a blocker; the worker does not reset it.

CAPTCHAs and anti-bot challenges (such as reCAPTCHA, hCaptcha, Cloudflare Turnstile, or Altcha) are
never solved, clicked through, or bypassed automatically; the worker stops immediately and reports
them as `needs_manual` blockers so you can complete them directly. Email verification, OTPs,
unsupported forms and missing facts also require applicant input. Universal unattended completion on
arbitrary employer sites is not guaranteed.

Only `submit_application` can activate a recognised final-submit control. It permits one attempt,
then refuses further mutations. `confirm_submission` requires new visible text explicitly confirming
application receipt; registration success is not sufficient. Confirmed receipt moves the ledger to
`sent` and Journey to `automated_application`. An unclear result, browser crash or timeout becomes
`uncertain`, retains receipts and is never automatically retried. When the web form fails to complete
*before* any submission attempt (`attempted = false`, e.g., CAPTCHA, account wall, or unsupported form)
and SMTP + email channel are enabled, Radius checks for an unambiguous, non-forbidden employer email
address (from the posting or discovered on the employer's page) and falls back to sending the application
by email using the same verified CV and cover letter PDFs. If no valid fallback email exists, a known
blocker becomes `needs_manual` and retains its reservation and daily slot: some websites save application
data on intermediate steps or uploads. The daily budget therefore counts started website attempts,
including blocked ones. Only explicit `confirm_not_sent` resolution releases a reservation.

Existing `form_ready` rows of the current mode are picked up when website automation is enabled.
Other blocked or uncertain rows require resolution. Dry run records the intended website action
as `dry_run_done` without opening a website, creating accounts, accepting terms or submitting.

### Resolving rows

`POST /api/v1/auto-apply/applications/{id}/resolve` on an `uncertain` or `needs_manual` row:

* `sent` → writes receipts and moves Journey on (use it after completing a form).
* `skipped` → keeps `send_attempted` and any receipts.
* `skipped` with `confirm_not_sent: true` → deletes the row's receipts (reason `rearmed`), so the
  role may be planned again.

### Batched update digests

Batched job update emails go to `RADIUS_AUTO_APPLY_NOTIFY_TO` on a configurable schedule
(`digest_interval_hours`, default **12 hours**, range 1–168 h) rather than sending one email per
job. Digests run while auto-apply is enabled and SMTP is configured; live mode is not required.
The recipient must equal `RADIUS_APPLY_FROM`, an address in `RADIUS_APPLY_ADDRESS_ALIASES`, or your
profile email; otherwise digests stay off (log code `notify_to_not_owned`).

The overview summarizes the last 24 hours: newly discovered postings (including how many remain
active, meet `min_score`, and reach `manual_score`), completed company discoveries and feed scans,
confirmed live auto-sends by channel, and employer inbox replies (when any arrived). Daily limit
usage resets at midnight UTC and includes uncertain attempts, and queue counts show the current
auto-apply backlog. These figures add context to existing updates and never trigger an email alone.

Each batched email groups new updates since the previous digest into up to four sections:

* **Applied** (`sent` email and website applications)
* **Failed / Check status** (`failed` and `uncertain` rows)
* **Needs your attention** (`needs_manual` rows, including `form_ready`, CAPTCHAs, verification codes, and hand-edited docs)
* **High match scores** (open non-LinkedIn jobs at or above `manual_score` left for you to apply personally)

Each ledger outcome is reported once, and each high-match or `form_ready` job is recorded in
`auto_apply_notified_jobs` so it is not repeated. Failed digests retry with backoff (15 min worker
cooldown, up to 5 attempts per row). `POST /api/v1/auto-apply/digest/send` triggers a batch on
demand. Digest Message-IDs are recorded in `auto_apply_notifications` so the read-only inbox
ignores them.

## Google Sheet of manual applications

Paste a "anyone with the link can view" Google Sheets link. The worker imports it every
`sheet_interval_minutes` (default 30); *Import now* runs it at once. Fetch and matching run
without locks. The rows are then published in one short transaction, replacing
`external_applications`. A failed or empty import (when the previous one had rows) keeps the last
good rows and records the error.

Rows match Radius jobs by normalised URL, or by company key plus normalised title. A matched row
moves an untouched Journey row forward (planned → open, applied → waiting for reply, interview,
accepted, rejected, closed) and never lowers a stage or overrides one you set. Dated rows count
toward momentum once per row key, matched or not.

Migration `0055_sheet_match_keys` backfills normalised title and URL lookup keys once, in bounded
pages without loading descriptions. Source job writes maintain these keys in the same transaction.
The initial backfill holds job writers until it commits. A database trigger retains later changes
from older workers in a durable queue, which imports reconcile in short transactions before matching.
Each import then queries only indexed URL/title candidates, reading company names live so renames
and feed ownership changes take effect immediately. Unmatched sheet rows are retained for duplicate
prevention and dated momentum; they do not create new job postings or Journey cards.

Live email is deferred (`sheet_stale`) while a configured sheet was never imported, failed its
last attempt, or is older than max(2 × interval, 6 h).

## Configuration

| Variable | Purpose |
|---|---|
| `RADIUS_AUTO_APPLY_LIVE=1` | Server gate for live email and website submission. |
| `RADIUS_AUTO_APPLY_ACCOUNTS_DIR` | Private persistent account-password directory for website automation. |
| `RADIUS_APPLY_SMTP_HOST`, `_PORT` (587), `_USER`, `_PASSWORD` or `_PASSWORD_FILE` | SMTP mailbox. |
| `RADIUS_APPLY_FROM` | Sender address. |
| `RADIUS_APPLY_ADDRESS_ALIASES` | Other addresses of yours (comma-separated). |
| `RADIUS_APPLY_SAVE_SENT` | Optional (`1`/`0`): copy sent application emails to the IMAP Sent folder (auto-enabled for GMX SMTP and non-auto-saving IMAP servers). |
| `RADIUS_APPLY_IMAP_SENT_FOLDER` | Optional explicit Sent folder name (e.g. `Gesendet` or `Sent`); auto-detected via IMAP `\Sent` when unset. |
| `RADIUS_AUTO_APPLY_NOTIFY_TO` | Batched job-update digest recipient (one of your own addresses). |
| `AUTO_APPLY_POLL_SECONDS`, `AUTO_APPLY_SEND_PAUSE_SECONDS` | Worker pacing (10 s, 30 s). |

Credentials and addresses come only from the environment. The API reports booleans only and never
returns an address or secret. Radius has no built-in login: keep `APP_BIND=127.0.0.1` unless the
app sits behind an authenticating proxy.

## API

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/auto-apply` | Settings, gates, SMTP/notify/inbox/sheet status, counts. |
| `PUT /api/v1/auto-apply` | Update settings (409 for live without the gate). |
| `POST /api/v1/auto-apply/sheet/import` | Import the sheet now. |
| `GET /api/v1/auto-apply/applications` | Ledger, filterable by state. |
| `GET /api/v1/auto-apply/applications/{id}` | Sent/prepared application preview (email, attachments, receipt, replies, log). |
| `GET /api/v1/auto-apply/applications/{id}/documents/{kind}/pdf` | Exact pinned CV or cover-letter PDF (`inline`, or `attachment` with `?download=true`). |
| `POST /api/v1/auto-apply/applications/{id}/resolve` | Resolve `uncertain`/`needs_manual`. |

Status, settings and ledger responses send `Cache-Control: no-store`.
