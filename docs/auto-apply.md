# Auto-apply

Auto-apply sends email applications for well-matching jobs and reminds you about web-form jobs
you need to finish yourself. It is opt-in: it starts **disabled** and in **dry run**. Settings live
under *Settings → Auto-apply*. Code: `app/auto_apply.py` (core), `app/auto_apply_api.py` (API),
`app/auto_apply_worker.py` (service `auto-apply-worker`), `auto_apply_sheet.py` (sheet parsing).
The read-only inbox is described in [auto-apply-inbox.md](auto-apply-inbox.md).

## Hard rules

1. **Never send the same application twice.** Before SMTP `DATA`, a per-job send receipt
   (`auto_apply_send_receipts`, one row per job of the vacancy group) and `send_attempted` are
   committed. Receipts have no profile key and closed-job cleanup keeps receipted jobs, so they
   survive profile deletion and pruning. A unique index allows one live ledger row per vacancy.
   Deleting the profile also switches auto-apply off and back to dry run.
2. **Never apply where you are already active.** A job is skipped when it (or its vacancy group)
   is in Journey with any stage other than `new`, appears in your sheet, or belongs to a company
   with an active Journey application, an active sheet row (`planned`, `applied`, `interview`,
   `accepted`) or an active ledger row. Scores at or above `manual_score` (85) are left to you;
   only `min_score` (60) to 84 is planned.
3. **Nothing reaches an employer** unless `enabled`, `mode = 'live'` **and** the server
   environment sets `RADIUS_AUTO_APPLY_LIVE=1`. Without the variable, `PUT mode=live` returns 409
   and the worker leaves live rows untouched.
4. **Sheet notes are never stored, logged or returned.** The parser drops every column it does not
   recognise, including `Notes / Salary`.
5. **No browser automation.** A job whose only channel is a web form becomes `needs_manual` with
   reason `form_ready` and an apply link ("Open to complete"), plus an email reminder to your own
   address. Interactive Apply Prep on the job page is a separate, user-driven feature.

A false "needs manual" or "skipped" is always acceptable; a duplicate application is not.

## Pipeline

Each worker cycle (back to back while there is work, every 10 s when idle):

1. **Sheet import** when due (also while auto-apply is off).
2. **Inbox poll** when switched on and due (every 5 minutes).
3. **Reconcile:** `sending` rows older than 45 minutes become `uncertain`.
4. When enabled: **plan**, **prepare**, **send** at most one email (30 s pause after a send),
   and send one **reminder digest**.

### Eligibility

`check_eligibility()` is the single rule set. The planner, the preparer and both pre-send
re-checks call it. A job must be active, unexpired, not on LinkedIn, freshly scored
(current `score_version`, no pending rematch) and inside the score band. It must also pass the
duplicate and activity rules above. For live email it also needs a fresh sheet and room under
the daily limit.

Reasons that clear by themselves (`daily_limit_reached`, `sheet_stale`, `smtp_not_configured`,
stale matches, active company blocks) defer a row. Any other reason skips it.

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
keys. Preparation queues the normal AI document preparation in the job's language, waits for both
PDFs to render and verify, then moves email rows to `ready` and form rows to `form_ready`.
Hand-edited documents, or a missing base CV in that language, mean `needs_manual`. When ChatGPT is
unavailable the row waits without using up an attempt.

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
  `applied` momentum event.

Dry run builds the same message and stops: the row becomes `dry_run_done` and SMTP is never
contacted.

### Resolving rows

`POST /api/v1/auto-apply/applications/{id}/resolve` on an `uncertain` or `needs_manual` row:

* `sent` → writes receipts and moves Journey on (use it after completing a form).
* `skipped` → keeps `send_attempted` and any receipts.
* `skipped` with `confirm_not_sent: true` → deletes the row's receipts (reason `rearmed`), so the
  role may be planned again.

### Reminders for web-form jobs

One digest (up to 20 jobs) goes to `RADIUS_AUTO_APPLY_NOTIFY_TO`, only while auto-apply is
enabled and SMTP is configured; live mode is not required. The recipient must equal
`RADIUS_APPLY_FROM`, an address in `RADIUS_APPLY_ADDRESS_ALIASES`, or your profile email;
otherwise reminders stay off (log code `notify_to_not_owned`). Each job is reminded once
(`auto_apply_notified_jobs`). A failed digest retries with backoff (5 attempts). A duplicate
reminder after an ambiguous failure is acceptable. Digest Message-IDs are recorded so the inbox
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
| `RADIUS_AUTO_APPLY_LIVE=1` | Server gate for live email. |
| `RADIUS_APPLY_SMTP_HOST`, `_PORT` (587), `_USER`, `_PASSWORD` or `_PASSWORD_FILE` | SMTP mailbox. |
| `RADIUS_APPLY_FROM` | Sender address. |
| `RADIUS_APPLY_ADDRESS_ALIASES` | Other addresses of yours (comma-separated). |
| `RADIUS_AUTO_APPLY_NOTIFY_TO` | Reminder recipient (one of your own addresses). |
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
| `POST /api/v1/auto-apply/applications/{id}/resolve` | Resolve `uncertain`/`needs_manual`. |

Status, settings and ledger responses send `Cache-Control: no-store`.
