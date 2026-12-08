# Auto-apply review round 16: decided fixes

> **Superseded (2026-12-08):** The live-form findings and notes below are superseded by
> [round 17](auto-apply-review-17.md): Radius never submits web forms in v1 (live form
> submission and `RADIUS_AUTO_APPLY_LIVE_FORMS` have been removed). Dry-run `no_post`
> form preparation, late `fetch`/XHR dry-run blocking, and start-chain redirect hardening
> remain in place.

sol re-checked `85926f1b`. Every mode is ready except live forms, which has 3 findings.
Every fix needs a test that fails without it (real Chromium where the finding came from
it).

1. **GET `fetch`/XHR requests are possibly submitting.**
   - After the initial-load exemption closes (`goto` returned), every request with
     Playwright resource type `fetch` or `xhr` counts as possibly submitting, **whatever
     its method**, to any host, in the shared classification used for direct requests and
     redirect hops.
   - Such a request goes through the same gates as any possible submission: the
     off-destination stop, the eligibility hold, the one-submission allowance, the
     request count, and `dry_run_done` in dry-run.
   - Accepted consequence: pages that load data with `fetch`/XHR after the first load end
     `dry_run_done` early in dry-run, or use their single submission allowance in live
     (later ones → `needs_manual`/`uncertain`). Live forms stay experimental behind
     `RADIUS_AUTO_APPLY_LIVE_FORMS`. Document this in `docs/auto-apply.md`, under known
     limits.
2. **Control characters in `Location` are invalid.** Before parsing or joining, a
   `Location` that contains any ASCII control character (`\x00`–`\x1f`, `\x7f`) after
   stripping leading and trailing whitespace is invalid → `redirect_chain_failed`. Also
   apply this to the start URL itself before the first GET.
3. **Non-ASCII and spaces stop the chain.** Before each prefetch GET, including the
   first, a URL whose path or query contains a non-ASCII character or a literal space is
   ambiguous → `redirect_chain_failed`. Percent-encoded forms stay allowed.

Docs: update `docs/auto-apply.md` and add a CHANGELOG line.
