# Auto-apply: review round 7 (sol's re-check of round 6) and the fix plan

The default configuration is a go. These fixes are what live email, live forms and the inbox
still need. Every fix fails closed.

1. **Email local part.** `o'connor@acme.de` must never become `connor@acme.de`.
   - The pattern accepts the full RFC 5322 atext set in the local part: ``! # $ % & ' * + - / = ? ^ _ ` { | } ~``.
   - An address is ambiguous, and gives no email channel, when the character directly before
     the match is itself an atext character or a dot.
   - Tests cover apostrophes, a plus tag, and a preceding-character ambiguity.
2. **Cross-origin subresource redirects.**
   - In autonomous sessions, a subresource (any non-document request) whose redirect hop
     changes origin is aborted: the resource does not load.
   - Same-origin hops are still followed with the per-hop check.
   - Document navigations keep the current hop logic.
   - Never forward `Referer`, `Authorization` or `Cookie` headers from the original request to
     a different origin: build the next hop's headers fresh, and let Chromium add cookies for
     document navigations.
   - Real-Chromium test: an `<img>` that redirects cross-origin to an allowed public fixture host
     is not requested at the second hop.
3. **Model call vs. inbox opt-out.**
   - Fix the `continue`/`break` bug, so that once the switch is off the batch stops.
   - Re-read the switch immediately before *each* model call, as now.
   - Document the residual: a switch-off committed while one call is already in flight takes
     effect after that call. The verdict from that call is discarded unapplied, so no effect is
     written.
4. **Stale sender trust.**
   - On a model retry, recompute `match_strength` from the re-parsed mail under the current
     configuration, and store the recomputed value.
   - The effect gate uses the recomputed strength.
   - Test: removing the authserv-id between poll and retry turns the mail into review only.
5. **Returned `Message-ID` in DSNs.**
   - Parse the returned original headers from the raw header bytes (or `msg.get_all` with
     `policy=compat32`, which keeps raw values), not from the stringified parsed header.
   - Exactly one `<…>` token with nothing after it; anything else makes the field malformed
     and the report has no effect.
   - Test: a folded second ID and trailing text.
6. **`ToolRefused` text.** Refusals returned to the agent use fixed codes plus fixed English
   text. They never include page-derived labels such as consent checkbox text.
7. **SMTP window (sol: "authorisation to SMTP gap").**
   - The email send path builds the message *before* the authorising transaction.
   - It opens and authenticates the SMTP connection *before* the authorising transaction too.
   - It then authorises (commit `sending`) and immediately calls `send_message`.
   - The window between the final eligibility check and transmission is therefore one SMTP
     DATA exchange.
   - If the SMTP connection drops before authorisation, retry normally (`send_attempted` is
     not set).
   - Document this in the residual risks.
