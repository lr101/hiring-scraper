# Project goal

Radius helps one person **find jobs, match them to their profile, and make applying
easier, stress-free and gamified**. Judge changes against that loop:

- **Find:** fresh, complete public job inventory; never lose crawled work to transient errors.
- **Match:** explainable, evidence-based ranking that stays current without blocking ingestion.
- **Apply:** fewer steps and less anxiety; show each application's status at a glance in Journey
  (no gamification); never submit without the applicant's opt-in; auto-apply is opt-in, dry-run by default, and never applies twice.

Prefer simple, robust designs over clever locking. Background work must degrade
gracefully (retry, queue, resume) rather than fail loudly. See `docs/architecture.md`
for the concurrency model.

# Local verification

- Run only focused tests and checks relevant to the change (e.g., affected unit/integration/frontend tests or targeted checks). Do not run the full quality, browser shard, PostgreSQL regression, or container (`scripts/ci/run.sh`) suites locally before pushing; rely on GitHub Actions to run the full CI suite on the PR.
- Report which targeted checks ran (and why if a relevant check could not run locally). Do not claim targeted local checks cover full CI, browser shards, container image builds, or PostgreSQL smoke behavior.
- When running targeted PostgreSQL checks locally, they create and drop a uniquely named database. Use only a local test server and credentials authorized to create and drop databases, never a production server. The migration check needs PostGIS and pgvector. See `docs/ci.md` for connection settings, sandboxing, and full CI commands when needed.
- Install missing tools or dependencies using the repository's pinned versions and lockfiles where practical. Never print database credentials or read private environment files into logs.

# Regression rules

- For each bug fix, reproduce the failure with a behavior test. Include a nearby case that should still succeed.
- Define the durable checkpoint for retryable work. Interrupt before and after commit, resume with a fresh session and verify completed work survives. Keep network calls outside write transactions.
- Reserve a stable business identity before an irreversible external action. Replay the request and verify one effect. An ambiguous outcome requires reconciliation before another attempt.
- Bound external input, query batches and worker concurrency. Test at the limit and beyond it. Use the existing performance baselines for memory and database costs.
- Distinguish unknown, partial and confirmed negative evidence. Test that partial inventories cannot close jobs, missing evidence cannot invent applicant facts and score penalties do not silently become eligibility gates.
- Keep defaults in executable configuration. Document decisions, constraints and operating steps in one place. Link to it and verify changed commands against the actual entry points.

# Code comments (pstack)

Follow pstack's `no-comments` (`comment-sicko`) standard across Python, TypeScript, CSS, and shell files:

- Do not add narration comments, section banners, numbered step comments, commented-out code, or workaround explanations. Make behavior obvious through naming, types, and structure.
- Keep comments only for: legal/license headers, non-obvious behavior forced by an external dependency/platform/vendor/protocol we cannot reshape, public API contract doc comments, issue/RFC links for constraints code cannot express, and necessary lint/compiler directives (`# noqa`, `/// <reference>`, `// prettier-ignore`).
