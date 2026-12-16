# Changelog

## [Unreleased]

### Upgrade notes

- Back up PostgreSQL and the Codex volume before upgrading. Stop older workers and deploy matching app and PostgreSQL 17 images with PostGIS and pgvector.
- Migration `0053` stops without deleting data if several profiles exist. Resolve them before retrying. Schedule `0055` during a quiet period because its sheet lookup backfill can block job writes.
- Keep live sending disabled during rollback. Downgrading through `0054` can erase send receipts. Reconcile attempts against sent mail before re-enabling delivery.

### Added

- Search German employers and public vacancies on a map, with optional municipality election context.
- Manage English and German CVs in one profile, track applications in Journey and follow weekly progress.
- Review tailored CVs and letters, export PDFs, attach supporting files and fill website forms for manual submission.
- Opt into dry-run application planning, email or website delivery, digest reminders, read-only sheet imports and employer reply tracking.
- Filter paused applications by reason and mode, then re-evaluate the backlog after fixing a blocker. Radius can also shorten AI drafts to fix PDF layout problems.
- Review missing job keywords that match your CV or profile, and allow grounded updates to the CV skills section during tailoring. Radius checks the wording again after AI edits and flags omissions for review.

### Changed

- Matching defaults to GPT-6 Luna through ChatGPT. Select local models explicitly in Settings. A CEFR level shortfall lowers the score while keeping the job visible.
- Missing jobs close after two complete scans. Partial inventories cannot establish that a vacancy disappeared.
- Background workers skip unchanged records and retry transient database failures without repeating completed crawls.

### Fixed

- Journey and auto-apply stay in sync. Starting an application yourself moves the job to In progress and out of the auto-apply queue. Marking a queued role Not interested also updates Journey. Unsent queue entries are cleared when the posting closes or disappears, or when Journey or your sheet already tracks the role.
- Bounded document parsing, browser reuse and indexed work selection reduce memory and disk pressure during discovery.
- Matching discards stale results after profile edits. Document preparation checks generated claims against CV evidence.
- Application reservations cover duplicate listings. Ambiguous sends remain pending manual resolution. Inbox processing commits each message with its effects and cursor.
- Corrected DOCX import fallback, mailbox cleanup and recovery from worker settings failures.

### Removed

- The browser add-on and legacy matching pipeline.
