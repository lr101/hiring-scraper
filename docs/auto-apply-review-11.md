# Auto-apply review round 11: decided fixes

sol re-checked `d05f67b5`. The default configuration is ready. The other modes are not.
The rounds keep finding edge cases in fine-grained classification, so this round
**replaces fine-grained rules with simpler, stricter ones** wherever possible. A false
"manual" or "malformed" outcome is always acceptable; a false send or bounce is not.
Every fix needs a test that fails without it.

## Live email

1. **R9-E1: compute the budget after checkout.** Open the connection or transaction
   first. Then, immediately before the first `SET LOCAL`, compute the remaining time.
   If it is under 1 s, roll back and take the timeout path (RSET best effort, close,
   retry, `send_attempted` unchanged).
2. **R9-E2: deadline inside the NOOP helper.** Pass the absolute deadline and the clock
   into `_smtp_noop_check`. After the reply arrives, or an exception, check the deadline
   **first**. If it has passed, the result is `timeout`, whatever the reply was. Only
   within the deadline is a non-250 reply interpreted as `connect_failed`.

## Live forms: simpler classification

3. **Initial load is sequence-based, not URL-based (R9-F3).** The initial load is the
   **first main-frame document request of the session and its redirect chain**, up to
   the first committed response. Track it by request identity/order and remove the URL
   comparison and its normalisation. Every later main-frame document request is a
   navigation under the rules below.
4. **All later main-frame navigations to the reserved host are possibly submitting
   (R9-F1, R9-F2a).** After the initial load, every main-frame document request to the
   reserved destination counts as possibly submitting, with or without a query string,
   including reloads, history navigations and every redirect hop. So do all non-GET
   requests and GET-form submissions, as before. The same function classifies direct
   requests and redirect hops; there is one code path. Main-frame navigations to other
   hosts remain off-destination (abort; dry-run → `dry_run_done`, live → `needs_manual`).
   This makes multi-page portals manual. That is accepted; document it.
5. **Re-check stop flags after every await (R9-F2b).** After the eligibility hold
   returns, and before consuming the slot or fetching, check that the session is not
   terminal and not closing. If it is, abort the request and do not consume the slot.
   Apply the same check before each redirect-hop fetch.
6. **The route hold is always armed (R9-F2c).** The pre-click check no longer sets
   `post_allowed` or skips anything in the route. The first possibly submitting request
   always runs the eligibility hold in `_route`, even when the pre-click check passed
   moments earlier. Keep the pre-click check as an extra early stop.

## Inbox: strict RFC 3464 shape

7. **Strict report layout (R9-I1).** Accept a DSN for automatic effects only when all
   of these hold:
   - The top level is `multipart/report` with `report-type=delivery-status`
     (case-insensitive).
   - There are exactly 3 top-level parts:
     1. `text/*`
     2. `message/delivery-status` or `message/global-delivery-status`
     3. a returned original (`message/rfc822`, `text/rfc822-headers`,
        `message/global`, `message/global-headers`)
   - The returned part yields exactly one Message-ID, which is the **only** ID used for
     matching. Remove the delivery-status `Original-Message-ID` fallback entirely.
   - No scan limit is reached (item 8).

   Anything else is malformed and has no automatic effect (the existing review/needs-manual
   path for unknown mail still applies).
8. **Full validation of the returned part; scan limits fail closed (R9-I2).**
   - For `message/rfc822` / `message/global`, parse the decoded bytes as a full message
     (not headers-only) and reject on any parse defect, including a missing inner closing
     boundary.
   - If any traversal or scan limit is reached (parts, depth, bytes), the report is
     malformed.
9. **Encoded words are opaque (R9-I3).** In the raw `In-Reply-To` / `References`
   values, replace every RFC 2047 encoded word (`=?charset?enc?text?=`, also when
   unterminated → treat the rest of the line as opaque) with a space, before stripping
   comments and extracting `<msg-id>` tokens.

## Docs

Update `docs/auto-apply.md` / `docs/auto-apply-inbox.md`. Note these points: multi-page
portals go to manual in live forms; only standard 3-part DSNs bounce automatically.
Add a CHANGELOG line.
