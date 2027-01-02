# Auto-apply

Auto-apply starts disabled and in dry run. Configure it under **Settings → Auto-apply**. [Inbox polling](auto-apply-inbox.md) has its own switch there. Sent auto-applications appear in **Journey → Applied**; anything needing approval, confirmation, or manual intervention appears in **Journey → To review**.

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
   limit as well. By default, scores from 60 through 84 qualify for planning. You can change both thresholds.
3. **Nothing reaches an employer** unless `enabled`, `mode = 'live'` **and** the server
   environment sets `RADIUS_AUTO_APPLY_LIVE=1`. Without the variable, `PUT mode=live` returns 409
   and the worker leaves live rows untouched.
4. **Sheet notes are never stored, logged or returned.** The parser drops every column it does not
   recognise, including `Notes / Salary`.
5. **Website automation is separately authorised.** Without `form_automation`, website jobs become
   `needs_manual` / `form_ready` ("Open to complete") plus an optional reminder. With it, live mode
   uses a worker-owned Chromium session to complete and submit the application. Interactive Apply
   Prep on a job page keeps its review-only guards.
6. **Live sending only runs between 07:00 and 22:00.** Live auto-apply emails and automated website
   submissions are blocked outside `07:00–22:00` in `RADIUS_AUTO_APPLY_TIMEZONE` (falling back to
   `TZ`, then `Europe/Berlin`). Planning, document preparation, approvals, dry runs, inbox polling,
   and sheet imports continue outside the window; ready live applications wait until `07:00`.

### Eligibility

`check_eligibility()` is the single rule set. The planner, the preparer and both pre-send
re-checks call it. A job must be active, unexpired, not on LinkedIn, freshly scored
(current `score_version`, no pending rematch), eligible (never `match_tier = 'unlikely'`,
`eligible = false`, or unverified language/work-authorization gates) and inside the score band.
A job lifted by a boosted profile language or a job direction must also reach the minimum score without the boost.
It must also pass the duplicate and activity rules above. Live email and
autonomous websites also need a fresh sheet. Both also need room under the daily limit.

The daily limit is editable in Settings from 1 to 100 (default 25) and resets at midnight UTC. Both
channels share it. Only live applications Radius actually sent count, including ones that bounced
later. An attempt holds a slot while it is in flight (`sending`) and frees it if it ends as
`needs_manual` or `uncertain`. Confirming an `uncertain` attempt as sent counts it on the day it was
attempted. Rows that need review, applications you complete yourself and dry runs never count.

### Website first, email last

`resolve_channel()` picks the website whenever Radius can use it. An application goes out by email only when:

* **website automation is on** and the browser reports `form_unavailable`: the exact job is open but has no
  working application form; or
* **website automation is off**, the posting names one application address, and no application form is
  known (no separate `apply_url`, and the posting is not hosted on an applicant tracking system); or
* the **Website applications** channel is off, so email is the only channel you allow.

Unsent rows follow this rule when it changes their route. They return to `preparing`, and any earlier
approval is cleared.

### Approval queue and circuit breaker

* **Approval queue (`require_approval`):** Optional setting (default off). When enabled, prepared live
  applications pause in `awaiting_approval` and stay in **Journey → To review** instead of sending immediately. Approving pins the exact
  document versions, renders, and target (`POST /api/v1/auto-apply/applications/{id}/approve`) and moves
  the row to `ready` for the worker to send through every normal live gate and receipt boundary.
  Hand-edited documents are allowed only through explicit approval; any post-approval change invalidates
  the approval back to `awaiting_approval`. Disabling `require_approval` never silently sends already-waiting rows.
* **Regenerating after profile changes:** Updating profile application inputs or the base CV marks
  prepared documents stale. Unattempted `awaiting_approval`, `dry_run_done`, `ready`, and `needs_manual`
  rows with outdated AI-generated documents can be re-queued in bulk (`POST /api/v1/auto-apply/regenerate-stale`)
  or individually from the job preview in Journey (`POST /api/v1/auto-apply/applications/{id}/regenerate`). Sent,
  attempted, receipted, and hand-edited rows are never overwritten automatically.
* **Circuit breaker:** Three consecutive live bounced emails or three consecutive live `uncertain`
  submissions pause future live sends while keeping inbox polling, sheet imports and digests active.
  Inspect the cause and call `POST /api/v1/auto-apply/resume` (or **Resume sending** in **Settings → Auto-apply**) to continue.

Reasons that clear by themselves (`daily_limit_reached`, `sheet_stale`, `smtp_not_configured`,
stale matches, active company blocks and the 15-day `company_cooldown`) defer a row. Any other
reason skips it.

### Staying in sync with Journey

* Sent live auto-applications move to **Journey → Applied** (`automated_application`). Applications
  needing approval, confirmation, manual completion, or recovery after a bounce stay in (or return to)
  **Journey → To review** (`new`), where the job preview exposes approval, re-check, re-render, and
  resolution controls directly.
* **Start application** on a job moves an untracked job to Journey
  **To apply** (`POST /api/v1/profiles/{id}/applications/{job_id}/start`). It never moves a job
  backwards and leaves closed postings alone.
* Moving a job to any Journey stage other than `new` immediately skips its unsent queue entries.
  The worker also sweeps the queue every `AUTO_APPLY_SUPERSEDE_SWEEP_SECONDS` (default 300), even
  while auto-apply is disabled. It skips unsent entries (`queued`, `preparing`, `awaiting_approval`,
  `ready`, `needs_manual`, `dry_run_done`) whose posting closed, expired or disappeared, or whose role
  Journey or the sheet already tracks. Rows with a send attempt, plus `sending` and `uncertain` rows,
  are never touched.
  Moving the job back to `new` in Journey lets the planner consider it again.
* **Not interested** in the auto-apply preview skips the entry for good and sets an untracked Journey job to
  `not_interested`. It never overwrites an existing Journey stage.

### Planning and preparation

The planner walks the score band (highest first) with a rotating cursor. Per mode, at most five
rows are being worked on at once. Rows waiting for you have their own limit: the daily limit, but
at least 25. Each planned row records its channel, target, vacancy key and company
keys. Preparation queues the normal AI document preparation (`cv` → `letter` → `review`) in the job's
unambiguous language, waits for `review` completion and both PDFs to pass strict readability, page-limit,
and layout checks (with zero high-severity grounding findings or fallback drafts), then moves email and
opted-in website rows to `awaiting_approval` (when `require_approval` is on) or `ready`; other form rows
become `form_ready`. Missing base CVs in the posting's language, ambiguous languages, single-PDF email
instructions, fallback drafts, or strict PDF/finding failures route to `needs_manual`. Hand-edited
documents route to `needs_manual` unless `require_approval` is enabled (in which case they wait in
`awaiting_approval` for explicit human sign-off). When ChatGPT is unavailable the row waits without using
up an attempt.

Documents you request yourself are prepared first, then jobs at or above the manual score, then
other automatic work. A second set is prepared in parallel only while the AI provider reports usage
below `RADIUS_PARALLEL_PREPARATION_QUOTA_PERCENT` (default 70). Providers that report no usage,
such as Claude, prepare one at a time. `RADIUS_PREPARATION_LANES=1` turns the second one off.

### Recovering applications in Needs manual

An application waiting for you keeps its Journey entry when the job's match score changes. The queue
sweep restores a missing entry while the job is open. Closed and expired jobs leave the list and are not
reported in the digest.

The **Needs you** tab in Journey collects every application that waits for you, including failed and unconfirmed sends.
Applications that need manual intervention appear in **Journey → To review** with an **Auto-apply: needs you**
(or **Auto-apply: approve** / **Auto-apply: check send**) badge. Open the role in Journey to inspect the
blocker, preview or download the prepared PDFs, re-check or re-render the application, mark it as sent,
or dismiss it as not interested.

You can also trigger batch re-evaluation via `POST /api/v1/auto-apply/recheck-manual`. This checks every
reason in the configured mode. Live re-evaluation can lead to automatic submissions when approval is off,
so mark any applications you already finished outside Radius as sent first. Dry runs stay in dry run.

The worker scans the existing backlog in batches, saving progress together with the rows it
queues. Repeating the request during a scan returns its progress. Switching modes or turning off
auto-apply cancels the remaining scan. The queued count measures applications returned to preparation.
Each one must still pass the normal checks. If approval is required, review **Awaiting approval**
to free up space for more jobs. A job that still fails eligibility stays on hold and can be
checked again later.

Radius leaves attempted, reserved, bounced and uncertain applications alone. It never clears a
receipt during re-evaluation. A previously ambiguous application route must now resolve clearly.
A changed recipient on an already addressed application requires personal review. For an unverified
draft, run full document preparation again before re-evaluating. A missing preparation record
cannot establish that a replacement was verified.

With ChatGPT connected, Radius can try up to two targeted edits for page limits, overflow or
entry breaks on current AI-generated documents. Only shorter wording in the affected document
is considered. Each attempt is recorded before generation. A replacement must pass grounding
and PDF checks before publication, and the worker checks the saved versions again before sending.
Repeating a scan does not reset the repair allowance for the same application and inputs.
Hand edits, fallback drafts and high-severity findings remain subject to review.

## Email delivery

Radius commits the reservation before SMTP DATA. A transport failure before DATA releases this attempt's receipts. Retries wait 10 minutes and then one hour. The third failure ends the attempt. A failed final authorization check defers sending.

Once DATA starts, an error leaves the application **uncertain**. Check your sent mail before resolving it. A successful send advances Journey. Failure to save a Sent copy cannot reverse it.

Dry run sends no application. **Rerun dry-run in live** rechecks eligibility and retains the dry-run history.

### Completing a website (live)

Enable **Website applications**, then **Allow automatic website submission, required account creation,
and required terms / privacy consent** in Settings. Connect ChatGPT, enable auto-apply, select Live,
and permit live submissions with `RADIUS_AUTO_APPLY_LIVE=1`. Choose a daily limit.

The worker rechecks eligibility and document freshness, then commits `sending`, `send_attempted`
and vacancy-wide receipts **before opening the browser**, releasing its database lock before network
work. The browser navigates to the ATS, fills supported fields from saved applicant facts, uploads
the verified PDFs, creates/logs into necessary accounts and accepts application terms and privacy
consent. Optional newsletters, talent pools and marketing are not authorised. Each browser mutation
rechecks the live gate, website opt-in, claim, eligibility and documents.

#### Browser automation backend (`agent-browser` over CDP)

Both interactive Apply Prep (`ApplySession`) and autonomous website Auto-apply (`AutonomousApplySession`)
use the pinned `agent-browser` CLI (`runtime/agent-browser/`, exported to `/opt/radius-agent-browser/bin/agent-browser`
in the release image) over CDP by default whenever the binary is available (`RADIUS_APPLY_BROWSER_BACKEND=auto`),
pointing `AGENT_BROWSER_EXECUTABLE_PATH` at the existing Chromium binary rather than downloading a second browser.
The AI model never gets shell access to `agent-browser`; every action still flows through Radius's MCP tool server
(`hiring_scraper/app/apply_mcp.py`) and enforces all Radius invariants before executing:

* **Context-preserving snapshots & bounded output:** `observe` captures `agent-browser snapshot -c` (compact tree,
  preserving screening questions, upload slot headings, cross-origin iframes, and Shadow DOM) bounded by
  `RADIUS_AGENT_BROWSER_MAX_OUTPUT` (default `18000`, clamped to `2000–80000`), alongside structured DOM frame
  metadata (`f0eN` refs, validation errors, and toggle `pressed` state).
* **ATS edge-case handling:** `upload_file` resolves hidden `<input type="file">` controls (inside labels, dropzones,
  and cross-origin iframes) or intercepts file choosers when clicking upload buttons; `fill` normalizes full dates on
  decomposed HTML5 `<input type="date">` spinbuttons and falls back to keystroke typing on autocomplete/combobox
  inputs that ignore synthetic fills; covered custom selects/controls fall back safely after passing all guards; and
  modal/Radix dropdowns report `overlay_open` and refuse stale background refs cleanly until refreshed.
* **SSRF, live takeover & daemon teardown:** Playwright attaches to the `agent-browser`-owned Chromium over CDP on
  `about:blank` before any external URL is opened, keeping `_route` SSRF (`_public_host`) and unauthorized non-GET
  POST blocking, live `Page.startScreencast` streaming, manual `user_input`, and manual `choose_file` intact. Every
  session isolates its daemon socket under its private `0o700` temp directory and terminates both the daemon and
  browser process on close, timeout, or failure. Set `RADIUS_APPLY_BROWSER_BACKEND=playwright` to use the legacy
  Playwright-only backend, or `agent-browser` to require it strictly without fallback.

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

Only `submit_application` can activate a recognised final-submit control. Before submitting, it
verifies that an available CV (and any requested cover-letter file input) was uploaded, and that no
enabled required field is empty or reporting a validation error. It clicks final submit at most once
without retrying an ambiguous click error, then refuses further mutations. `confirm_submission`
requires newly visible text explicitly confirming application receipt; registration success is not
sufficient. Confirmed receipt moves the ledger to `sent` and Journey to `automated_application`. An
unclear result, browser crash or timeout becomes `uncertain`, retains receipts and is never
automatically retried. When the browser reports `form_unavailable` *before* any submission attempt
(`submit_clicked = false`) and SMTP + email channel are enabled, Radius falls back to email, unless the
posting prohibits email applications. A CAPTCHA, login, missing fact or untyped failure means a form
may exist, so the row becomes `needs_manual` instead. Before planning or sending, `posting_readiness`
rejects explicitly expired postings and holds foreign-country or unusually thin postings for review.
Fallback email discovery requires an unambiguous, non-forbidden employer email address that either
carries explicit application intent or is a recruiting mailbox on the employer's domain (never
addresses extracted from the browser assistant's own prose or questions-only contacts) and sends the
same verified CV and cover letter PDFs. Before sending by email, Radius also verifies
recipient-to-salutation consistency, posting-requested salary, start date, and reference codes, and
email attachment size limits, routing missing or mismatched items to `needs_manual` with a specific
reason. Changing a row's recipient clears any prior approval. If no valid fallback email exists, a
known blocker becomes `needs_manual` and retains its reservation unless the applicant
dismisses a never-submitted form in Journey (`not_interested`) or resolves it with explicit
`confirm_not_sent`.

Existing `form_ready` rows of the current mode are picked up when website automation is enabled
and live approval is off. With live approval on, use **Re-evaluate all** to route them to approval.
Started website attempts and uncertain outcomes require resolution. Dry run records the intended website action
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

Each digest is one table (status, role, company, score, note) followed by a short "Last 24
hours" table. Every role links to its job page in Radius (`RADIUS_PUBLIC_URL/jobs/<id>`), not to
the employer's site, so its data and Journey status stay one click away. Without a public
`RADIUS_PUBLIC_URL` the roles are listed without links.

### Top-match alerts

Jobs at or above the manual score are emailed as soon as their documents are ready, checked every
minute, under the same recipient rules as digests. Each job is announced once, so the next digest
leaves it out.

## Google Sheet of manual applications

Paste an "anyone with the link can view" Google Sheets link. The worker imports it every
`sheet_interval_minutes` (default 30); *Import now* runs it at once. Fetch and matching run
without locks. The rows are then published in one short transaction, replacing
`external_applications`. A failed or empty import (when the previous one had rows) keeps the last
good rows and records the error.

Rows match Radius jobs by normalised URL, or by company key plus normalised title. A matched row
moves an untouched Journey row forward (planned → open, applied → waiting for reply, interview,
accepted, rejected, closed) and never lowers a stage or overrides one you set. Dated rows count toward momentum once per row key.

Live email is deferred (`sheet_stale`) while a configured sheet was never imported, failed its
last attempt, or is older than max(2 × interval, 6 h).

## Configuration

| Variable | Purpose |
|---|---|
| `RADIUS_AUTO_APPLY_LIVE=1` | Server gate for live email and website submission. |
| `RADIUS_APPLY_BROWSER_BACKEND` | Browser backend for interactive Apply Prep and autonomous website Auto-apply: `auto` (default: uses `agent-browser` when installed, else `playwright`), `agent-browser` (strict), or `playwright`. |
| `RADIUS_AGENT_BROWSER_BIN` | Optional path to the pinned `agent-browser` binary (image default `/opt/radius-agent-browser/bin/agent-browser`). |
| `AGENT_BROWSER_EXECUTABLE_PATH` | Existing Chromium executable used by `agent-browser` (image default `/opt/radius-chromium/chrome-headless-shell`). |
| `RADIUS_AGENT_BROWSER_MAX_OUTPUT` | Character cap for compact accessibility snapshots (`2000–80000`, default `18000`). |
| `RADIUS_AUTO_APPLY_TIMEZONE` | IANA timezone for the `07:00–22:00` live sending window (defaults to `TZ`, then `Europe/Berlin`). |
| `RADIUS_AUTO_APPLY_ACCOUNTS_DIR` | Private persistent account-password directory for website automation. |
| `RADIUS_APPLY_SMTP_HOST`, `_PORT` (587), `_USER`, `_PASSWORD` or `_PASSWORD_FILE` | SMTP mailbox. |
| `RADIUS_APPLY_FROM` | Sender address. |
| `RADIUS_APPLY_ADDRESS_ALIASES` | Other addresses of yours (comma-separated). |
| `RADIUS_APPLY_SAVE_SENT` | Optional (`1`/`0`): copy sent application emails to the IMAP Sent folder (auto-enabled for GMX SMTP and non-auto-saving IMAP servers). |
| `RADIUS_APPLY_IMAP_SENT_FOLDER` | Optional explicit Sent folder name (e.g. `Gesendet` or `Sent`); auto-detected via IMAP `\Sent` when unset. |
| `RADIUS_AUTO_APPLY_NOTIFY_TO` | Batched job-update digest recipient (one of your own addresses). |
| `RADIUS_PUBLIC_URL` | Public base URL of this Radius instance for digest links (Compose default `https://jobs.lr-projects.de`). |
| `AUTO_APPLY_POLL_SECONDS`, `AUTO_APPLY_SEND_PAUSE_SECONDS` | Worker pacing (10 s, 30 s). |

Radius has no built-in login. Set `APP_BIND=127.0.0.1` unless an authenticating proxy protects the service. Store credentials outside the repository.
