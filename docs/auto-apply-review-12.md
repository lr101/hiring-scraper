# Auto-apply review round 12: decided fixes

sol re-checked `3f2f24e8`.
- Default configuration: ready.
- Live email (email channel only): ready.
- Live forms and inbox: not ready.

Every fix below needs a test that fails without it.

## Live forms

1. **F3: initial-load exemption by request identity, closed when `goto` returns.**
   - Record the first main-frame document request **synchronously**, as the very first
     action in the route handler, before any await (DNS/egress checks). Store the
     Playwright `Request` object.
   - A later request is part of the initial load only if its `redirected_from` chain
     reaches that recorded `Request` object. Do not compare URLs, and do not use a
     "until commit" heuristic.
   - Close the exemption permanently when the initial `page.goto()` returns or raises.
     After that, no request is exempt, including one reached through a fragment-only
     redirect.
   - Add a real-Chromium regression: a `302` to `#anchor`, then `/next?stage=2`. In dry
     run, no request reaches the server, and the session ends `dry_run_done`.
2. **F2b: set the terminal state before any await on every stop path.**
   - Every branch that ends the session (off-destination, replay, eligibility failure,
     consumed-slot replay, any `_stop_session` caller) sets the terminal/closing flags
     synchronously **before** awaiting `route.abort()` or anything else.
   - Add a test where a pending eligibility hold resumes after a concurrent stop and its
     POST is not forwarded.

## Inbox

3. **I1: reject defective or ambiguous Content-Type headers.**
   - For every part used in the layout check, the raw `Content-Type` header must exist
     exactly once, have a `type/subtype` shape, and produce no header defects under
     `policy.default` parsing (`InvalidHeaderDefect`, missing subtype, and so on).
   - Do not rely on `get_content_type()`'s fallback.
   - Any problem makes the report malformed.
4. **I2a: decode and check during the bounded walk.**
   - For every leaf part inside the returned message, decode the payload
     (`get_payload(decode=True)` for base64/QP) and fail on any defect it records,
     including `InvalidBase64*Defect`. The base64 check is strict `validate=True`.
   - Fail on structured-header defects on every node's `Content-Type`,
     `Content-Transfer-Encoding` and `Content-Disposition`.
   - Keep the raw `Message-ID` parsing for exact matching.
5. **I2b: one scan budget for everything.** The same budget counts MIME nodes **and**
   raw delivery-status recipient/per-message blocks, in both `message/delivery-status`
   and `message/global-delivery-status`. Reaching the budget makes the whole report
   malformed.

## Docs

Update `docs/auto-apply.md` / `docs/auto-apply-inbox.md` and the CHANGELOG.
