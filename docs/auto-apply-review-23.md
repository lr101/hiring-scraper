# Auto-apply round 23: decided fixes

sol reviewed `14979de4`. 5 findings. Every fix needs a test that fails without it.

1. **The pre-DATA read re-checks the full eligibility, not just the gates.**
   - Make the final read before DATA (application email) call one shared function. Run
     it read-only and without locks.
   - That function checks:
     - the gates: `enabled`, mode `live`, `RADIUS_AUTO_APPLY_LIVE`;
     - that `'email'` is still in `settings.channels`;
     - the claim token;
     - the manual job/company blockers: Journey applications, sheet rows, active company
       blocks. Exclude this row's own reservation or receipt from these.
   - Any failure → the existing pre-DATA abort path.
2. *(Covered by 1.)* The test: Journey `waiting_for_reply` set after the authorising
   commit → no DATA.
3. **Reminders re-check recipient ownership before DATA.** Right before the digest's
   `DATA`, re-run the ownership check (`RADIUS_APPLY_FROM`, the aliases, the current
   profile email) and the master switch. On a mismatch → no DATA, close SMTP, and release
   the reservations by token (a definite failure without backoff penalty; it will be
   re-claimed once it is valid again).
4. **`List-` prefix check.** Any header whose name starts with `List-`
   (case-insensitive) counts as list mail. Replace the fixed list.
5. **The inbox dedupe fingerprint includes the Message-ID.**
   - New fingerprints include the valid, exact Message-ID when present.
   - Falling back to a legacy fingerprint (without the ID) only counts as a duplicate when
     the stored row's Message-ID equals the new one, or both are missing.
   - Never overwrite a stored row's UID with a message that has a different Message-ID.
   - Test: two messages that are identical except for Message-ID/In-Reply-To are stored
     as two rows.

Docs: update `docs/auto-apply.md` / `docs/auto-apply-inbox.md` and the CHANGELOG.
