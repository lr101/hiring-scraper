# Auto-apply round 21: decided fixes

sol reviewed `06ea041c`. 3 findings. Every fix needs a test that fails without it.

1. **Pruning never removes a receipted job.**
   - Closed-job cleanup (`cleanup.py`) excludes every job referenced by
     `auto_apply_send_receipts.job_id` (and by `auto_apply_notified_jobs.job_id`).
   - Their vacancy identity rows (`vacancy_key` / group membership / canonical listing
     identity) are therefore kept too.
   - Test: mark sent, delete the profile, prune, re-ingest the same listing under a new
     job id → not eligible.
2. **Hold the vacancy identity writer lock through authorisation.**
   - In the authorising transaction, before the final eligibility check, acquire the lock
     the vacancy indexer takes when it writes group membership (find it in the indexer).
     Use a `try` variant, or `lock_timeout` ≤ 5 s.
   - If the lock is busy → defer (`vacancy_index_busy`, retry in 1 min); nothing sent.
   - Hold it until the receipt commit.
   - Keep the E1 lock order: take the indexer lock first if the indexer takes it before
     anything auto-apply locks; otherwise document the order. Make sure no deadlock with
     the indexer is possible.
   - Test: a merge attempted during authorisation waits or defers, and the duplicate is
     not sent.
3. **Rematched messages go through the no-effect rules.** Before any model retry or
   effect on a rematched or refetched message, re-apply `no_effect_reason()`
   (auto-replies, bulk mail, and so on). A message with a no-effect reason never changes
   a Journey stage. Check every path that can lead to an effect for the same gap
   (initial ingest, retry, rematch). Test with and without authserv.

Docs: update `docs/auto-apply.md` / `docs/auto-apply-inbox.md` and the CHANGELOG.
