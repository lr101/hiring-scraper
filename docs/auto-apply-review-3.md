# Auto-apply: review round 3 (sol re-check of the round-1 fixes) and the fix plan

The re-check of a356c2f4 found 5 items fixed and 15 partially fixed, plus new findings. The
root cause behind most of the form findings is that the send is authorised at the *end* of a
browser session in which the site can already post data. The design change below removes that
whole class of problems instead of patching each path.

## A. Design change: a live form session is the send

1. **Authorise before the browser starts.** For a live form row, the full authorisation runs
   (settings, live gate, eligibility, documents, channel/target, daily limit) in the same
   transaction that moves the row to `sending` (`send_attempted = true`, `claim_token`,
   `sending_started_at`). This happens *before* the session opens the first page, so every
   request the session makes is covered by that reservation. The company block and role dedupe hold for the
   whole session.
2. **Before a live session is authorised, nothing can post.** The autonomous session starts in
   `no_post` mode (the same as dry-run): every non-GET request and every WebSocket is aborted. A live
   session switches to `post_allowed` only after the authorising commit, which now always
   happens first, so in practice live sessions run in `post_allowed` from the start and dry-run
   sessions never leave `no_post`.
3. **Outcome of a live session:**
   - **Confirmation detected** (item C3) → `sent`.
   - **No non-GET request ever left the browser** (the session counts them) → nothing can have been
     submitted. The row returns to `ready` (retry with backoff) or `needs_manual`, with
     `send_attempted` cleared in the same fenced write. This is the only automatic clearing of
     `send_attempted`, and it is safe because no request could have carried the application.
   - **Any non-GET left the browser and there is no clear confirmation** → `uncertain` (applicant checks).
   - A step that cannot be identified safely (login, account creation, CAPTCHA, unknown required
     question) ends the session. It is `needs_manual` if no non-GET left, otherwise `uncertain`.
4. Raise the `sending` lease to 45 minutes (above `AGENT_SECONDS` = 25 min plus browser
   start-up). A live session checks its own claim token is still current before each tool call,
   and stops if the token is gone.
5. `submit_application` stays the single guarded click (exactly one dispatch and no fallback click; on a timeout
   after dispatch the outcome is evaluated as in A3). The guard now checks the frame that holds the
   filled form and that form's `action` host (C1).

## B. Dry-run

1. Add an explicit WebSocket block (`context.route_web_socket` for all URLs, closing the socket) before any page
   is created, in both dry-run and pre-authorisation `no_post` mode.
2. A blocked request ends the dry run as "stopped at step N (would need to post)" only when it is
   attributable to advancing the application: it is a navigation request, or a fetch/XHR to the
   form frame's host (or form `action` host) within 3 seconds after an agent click or key press.
   Other blocked requests (analytics, beacons, third-party hosts) are silently aborted and counted.

## C. Browser destinations

1. **Redirects are checked before connecting.** In autonomous sessions, route every request via
   `route.fetch(max_redirects=0)` and fulfil the response. A 3xx response is fulfilled as-is, so
   Chromium issues the next hop as a new request, which the route checks again. Every hop gets the
   public-host and LinkedIn checks before any connection. Canonicalise hostnames first:
   lowercase, strip the trailing dot, IDNA-encode. A LinkedIn check matches `linkedin.com`, `lnkd.in`
   and their subdomains.
2. **The submission destination must match the reservation.** The guard checks the host of the frame holding the
   form and the form's resolved `action` URL. Both must equal the reserved target host, or share its
   registrable domain. On a multi-tenant ATS domain (`myworkdayjobs.com`, `workday.com`,
   `greenhouse.io`, `lever.co`, `personio.de`, `personio.com`, `softgarden.io`, `softgarden.de`,
   `dvinci-easy.com`, `smartrecruiters.com`, `successfactors.*`, `recruitee.com`, `join.com`,
   `workable.com`, `ashbyhq.com`), the host must match the reserved host *exactly*, since different
   tenants are different employers.
3. **Confirmation.** Read the form's frame (and the top page) before and after the click. `sent`
   requires new, affirmative application-confirmation wording ("thank you for your application",
   "application (has been )?(received|submitted|sent)", "Bewerbung (ist )?(eingegangen|erhalten|
   übermittelt|versendet)", "vielen Dank für Ihre Bewerbung", "hemos recibido tu candidatura"). It is
   rejected when the same block contains error or negation wording ("could not", "konnte nicht",
   "error", "Fehler", "failed", "fehlgeschlagen", "required", "Pflichtfeld", "invalid", "ungültig",
   "no se pudo").
4. **Diagnostics hold a host and a reason only.** Egress and guard log entries store the canonical hostname and a fixed
   reason code. They never hold a URL path or query. This applies to existing log lines that copy URLs into the ledger too.

## D. Ledger, planner and channels

1. **A sent row keeps blocking the company.** A `sent` ledger row blocks its company unless the job's current Journey
   stage is terminal (`rejected`, `closed`, `not_interested`). An explicit `new` stage does *not*
   release it. The post-send Journey write still respects explicit decisions.
2. **One channel resolver** (`resolve_channel(job, settings, smtp_configured)`) is used at planning, at the form
   claim and at the final authorisation, so they can never disagree.
3. **A worker gated off live leaves live rows alone.** It never consumes a live `ready` row as
   `dry_run_done`. Live and dry-run rows are separate; the mode is fixed when the row is planned.
4. **Rearm is explicit.** The "allow again" confirmation sets `rearmed_at`. The planner reconsiders a
   row when `rearmed_at` is newer than the row's last attempt, or when its inputs changed. Input
   comparisons are null-safe (`IS DISTINCT FROM`).
5. **A transient block is not a skip.** A row in `preparing` that hits a transient block (company active, daily limit) stays
   `preparing` with a defer time; it is never turned into `skipped`.
6. **Stale documents fail closed.** A missing fresh digest or a missing render id counts as stale and sends the row back to `preparing`.
7. **The application address must sit in the application clause.** Split the text into clauses on `.`, `;`, `!`, `?`, line breaks, and before
   "Fragen", "questions", "Rückfragen", "Ansprechpartner", "contact", "Kontakt". The email address and
   the application wording must be in the same clause.

## E. Locks and the sheet import

1. **Lock order is always:** `auto_apply_authorise` advisory lock (transaction-level) → settings row →
   ledger rows → job_applications rows. The inbox takes the advisory lock at the start of each
   message's effect transaction, before touching any ledger or Journey row (including the
   Message-ID write). Network I/O (SMTP, IMAP, sheet fetch, the browser) never happens while it is held.
2. **Sheet import:**
   - Fetch without holding any database lock.
   - Compute the job matches outside the lock, in bounded batches.
   - The publish is one short transaction: take the advisory lock, then the settings row `FOR UPDATE`. Require
     `settings.sheet_url IS NOT DISTINCT FROM import_url`, or abort without publishing. Then
     replace the rows.
   - Concurrent imports coalesce: a transaction-level `pg_try_advisory_xact_lock` on an import
     key. If the lock is taken, return "import already running".
   - Use no session-level lock held across the fetch, and only one pooled connection at a time.

## F. Migrations: squash before release

Migrations 0054–0057 have never been deployed (the branch is unmerged). Squash them into a
single `0054_auto_apply` holding the final schema. Remove the backfill and provenance-guessing
code (there is no historical data). Update `tests/test_migration_history.py` to a single
up/down/up test, plus any lists of revisions or tables in the test harness and entrypoint.
`down_revision` stays `0053_single_profile`.

## Accepted residual risks (document in docs/auto-apply.md)

- A match score can cross `manual_score` between the final check and the send. Very fitting
  stays manual on a best-effort basis, re-checked at authorisation. This is acceptable because the
  final check runs seconds before the send.
- The applicant saving an application at the same company during an in-flight send. Same reasoning.
- A sender process suspended for longer than the lease (45 min) and then resumed can still finish its
  external send after recovery marked the row `uncertain`. Its database writes are fenced by the
  claim token. The applicant sees the `uncertain` row and checks.
- DNS rebinding between the check and the connection (same as interactive sessions).
- Sites that submit applications with a plain GET request are not detected as posts in dry-run.
