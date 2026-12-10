# Auto-apply round 17: no live form submission in v1; email notification instead

The user's decision (2026-12-08): Radius never submits web forms itself in v1. Jobs whose
only channel is a form are prepared, and the user gets an email to submit them manually.
Email applications and the inbox stay as they are; sol rated them ready.

## 1. Remove live form submission

- Remove the `RADIUS_AUTO_APPLY_LIVE_FORMS` gate and every code path that can make an
  autonomous form session submit. That covers `authorised=True` sessions, the
  live-session eligibility hold, the submission allowance, the `submit_application` path
  that clicks in live, and form `send_attempted` handling. Delete the code; do not just
  leave it unreachable. The form session always runs in `no_post` (dry-run) mode, so every
  non-GET is blocked and every possible submission ends the session.
- Keep the dry-run form session: it fills the form and records what it would submit,
  for review.
- **Live mode, form channel:** run the dry-run session to prepare the application. Then
  set the ledger row to `needs_manual` with the new reason `form_ready`, unless the
  session already ended with another manual reason. Nothing goes to the employer.
- **Dry-run mode:** unchanged (`dry_run_done`).
- Remove the live-form tests. Keep, and where needed adapt, the dry-run form and
  egress/no-post tests.
- Update `.env.example`, `README.md`, `compose.yaml`, `docker/entrypoint.py`,
  `docs/auto-apply.md`, `docs/architecture.md` and `CHANGELOG.md`. Say that v1 never
  submits forms.

## 2. Notification email for manual form submission

- **Config:** a new env var, `RADIUS_AUTO_APPLY_NOTIFY_TO`, holds one address. If it is
  unset, no notification is sent and the rest works as before.
  - Validate it with the existing address parser and reject anything malformed (log a
    fixed code, never the value).
  - It uses the same SMTP settings as the email channel (`RADIUS_APPLY_SMTP_*`).
- **When:** a ledger row enters `needs_manual` with reason `form_ready`. This is a
  notification to the user, not an application. It does **not** depend on
  `RADIUS_AUTO_APPLY_LIVE`; it requires only `RADIUS_AUTO_APPLY_NOTIFY_TO` and SMTP.
- **Exactly once per row:**
  - Add a nullable `notified_at` column to `auto_applications`. Amend the unmerged
    `0054_auto_apply` migration; do not add a new one.
  - The worker claims un-notified rows with `FOR UPDATE SKIP LOCKED`, sends one
    **digest** email per worker cycle listing all of them (at most 20 per email; the rest
    go in the next cycle), then sets `notified_at`.
  - If sending fails, leave `notified_at` null and retry on the next cycle, with a
    backoff (`notify_attempts`, max 5). Then give up and log a fixed code.
  - A duplicate notification after a crash is acceptable, since it is only a reminder.
    A missed one is not.
- **Content (plain text, plus a simple HTML part):**
  - Subject: `Radius: N application(s) ready to submit`.
  - Per job: the title, the company, the match score, the apply URL, and a link to the
    job in Radius. Build the link from the existing public base URL setting if there is
    one; otherwise leave it out.
  - Leave out the filled form contents, CV text, and sheet notes.
  - Recipient: only `RADIUS_AUTO_APPLY_NOTIFY_TO`. It must never go to an employer
    address; add a test for that.
  - Its `Message-ID` and `From` must not create a ledger match in the inbox reader. Add
    a test that the inbox ignores the notification (no effect on any row).
- **UI:** in the Auto-apply settings and list, show `form_ready` rows as "Ready for you
  to submit", with the apply link. Show the notification status: sent / pending / not
  configured.

## 3. Tests and docs

- New tests:
  - the form channel in live mode ends `form_ready` without sending a request to the
    employer (no non-GET leaves; covered by the existing no-post Chromium tests);
  - the digest is sent once, with batching at 20;
  - the retry and backoff after a send failure, and that a failure never affects the row
    state;
  - `NOTIFY_TO` unset → nothing sent;
  - the recipient is never an employer;
  - the inbox ignores the notification.
- Mark `docs/auto-apply-review-16.md`'s open form findings as superseded by this
  decision.
