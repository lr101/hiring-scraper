# Auto-apply round 18: decided fixes

sol reviewed `d3285a9e` (no live forms + notification). Decisions below; every fix needs a
test that fails without it.

## 1. No browser preparation in v1 (P1, and the "unfinished = ready" P2)

- Auto-apply no longer opens employer pages at all. Delete the autonomous browser
  session path that auto-apply uses: `run_autonomous`/`execute_form_application`'s
  browser run, the autonomous-only routing, init scripts and start-chain prefetch, and the
  autonomous apply_mcp tools. The interactive Apply Prep that the user drives in the app
  is a separate feature; leave it exactly as it was on `main`.
  - If code was changed for autonomous mode in shared files (apply_session.py,
    apply_mcp.py), revert those files to their `main` behaviour wherever only the
    autonomous mode needed the change. Check with `git diff origin/main -- <file>`; the
    goal is a minimal diff against main for these files.
- A job whose only channel is a form, in **both** modes, goes straight to
  `needs_manual` with reason `form_ready`. No browser runs and nothing is sent. Because
  nothing is sent, there is no dry-run distinction.
- UI wording: "Open to complete", with the apply link, never "Ready to submit". The
  digest subject is `Radius: N application(s) to complete`.
- Remove the browser tests that only cover autonomous sessions. Keep every test for the
  interactive Apply Prep.

## 2. Inbox ignores only our own digests (P2)

- Generate the digest Message-ID as `<radius-notify.{uuid4}@{from-domain}>` and record
  it in a new table `auto_apply_notifications` (id, message_id unique, sent_at,
  row_count). Amend `0054_auto_apply`.
- The inbox ignores a message only if its `Message-ID` **exactly matches** a recorded
  digest ID. Remove the header-marker and From-address filter entirely. Copying the
  marker headers has no effect.
- Test: a mail with the marker headers and the user's From, but an unknown Message-ID,
  is stored and processed normally.

## 3. Fenced notification claims (P2)

- Add a `notify_claim_token` (uuid) and `notify_claimed_at` to the rows. A claim sets
  the token; the lease is 15 min.
- The SMTP send has a hard total timeout of 60 s (socket timeout plus a monotonic check).
- Finalisation (`notified_at`, or a backoff on failure) updates only rows whose token
  still matches. Measure the backoff from the time of failure.
- Clear the token on finalisation.
- Test: an expired lease is reclaimed by a second worker, and the first worker's late
  finalisation changes nothing.

## 4. Quota counts only email sends (P2)

The live email daily/weekly quota counts only rows with `channel = 'email'` that have
`send_attempted`. A `form_ready` row the user marks as done never counts.

## 5. Notification address (P2/P3)

- Validate `RADIUS_AUTO_APPLY_NOTIFY_TO` fully: the local part by the existing atext
  rules, and every domain label 1–63 characters of `[A-Za-z0-9-]`, not starting or
  ending with `-`, with at least two labels.
- Invalid → notifications disabled, the fixed log code only.
- The API never returns any address: `smtp.from_address` and the notify address are
  replaced by booleans (`configured`).
- Document that `NOTIFY_TO` must be the user's own mailbox; it is the user's own env
  setting, so it is trusted.

## Docs

Update `docs/auto-apply.md`, `README.md`, `.env.example` and the CHANGELOG to describe
v1 as: email applications plus "open to complete" reminders for forms; no browser
automation in auto-apply.
