# Auto-apply round 22: decided fixes

sol reviewed `f1a91c29`. 4 findings. Every fix needs a test that fails without it.

1. **Re-check the gates immediately before DATA (no lock held during SMTP).**
   - Right before `server.data(...)`, in a short separate read (no locks, no row writes),
     re-read `settings.enabled`, `settings.mode == 'live'`, `RADIUS_AUTO_APPLY_LIVE`, and
     the row's `claim_token`.
   - If any gate is off, or the token is gone → take the existing proven pre-DATA abort
     path: close SMTP, delete the receipts by token, return the row to `ready` with
     `send_attempted = false`.
   - We do **not** hold a DB lock across network I/O (E1 rule). The remaining window,
     milliseconds between this read and DATA, is an accepted residual risk. Document it
     in "Accepted residual risks".
   - Test: switching off after the authorising commit and before DATA → no DATA.
2. **The reminder recipient must be the applicant's own address.**
   `RADIUS_AUTO_APPLY_NOTIFY_TO` is accepted only if, case-insensitively, it equals one of:
   - `RADIUS_APPLY_FROM`
   - an address in `RADIUS_APPLY_ADDRESS_ALIASES`
   - the profile's own email field, if the profile has one

   Otherwise reminders are disabled (`notify_to_not_owned`, a fixed log code, no value).
   The settings API shows `recipient_owned: false`. Document this.
3. **The DSN exception covers only `Auto-Submitted`.** A DSN is exempt only from the
   `Auto-Submitted: auto-replied/auto-generated` rule. `Precedence: bulk|list|junk`,
   `List-Id`, `List-Unsubscribe` and the other bulk/list checks still apply to DSNs and
   suppress automatic effects.
4. **Every header occurrence counts.** For each no-effect header (`Auto-Submitted`,
   `Precedence`, `X-Auto-Response-Suppress`, `List-*`, and so on), check **all**
   occurrences (`get_all`). If any occurrence indicates bulk, list or auto-reply, there is
   no automatic effect. Apply this on every parse path.

Docs: update `docs/auto-apply.md` / `docs/auto-apply-inbox.md`, `.env.example` and the
CHANGELOG.
