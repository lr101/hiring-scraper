# Changelog

## [Unreleased]

### Upgrade notes

- Back up PostgreSQL and the Codex volume before upgrading. Stop older workers and deploy matching app and PostgreSQL 17 images with PostGIS and pgvector.
- Migration `0053` stops without deleting data if several profiles exist. Resolve them before retrying. Schedule `0055` during a quiet period because its sheet lookup backfill can block job writes.
- Keep live sending disabled during rollback. Downgrading through `0054` can erase send receipts. Reconcile attempts against sent mail before re-enabling delivery.

### Added

- Search German employers and public vacancies on a map, with optional municipality election context.
- Manage English and German CVs in one profile and track applications in Journey.
- Review tailored CVs and letters, export PDFs, attach supporting files and fill website forms for manual submission.
- Opt into dry-run application planning, email or website delivery, digest reminders, read-only sheet imports and employer reply tracking.
- Filter paused applications by reason and mode, then re-evaluate the backlog after fixing a blocker. Radius can also shorten AI drafts to fix PDF layout problems.
- Read Workday, softgarden, SuccessFactors and onlyfy job boards directly, with full job descriptions. SuccessFactors works for career sites on the employer's own domain.
- Journey has a **Needs you** tab with every job auto-apply is waiting on you for.
- Boost a language in your profile. Jobs that require or welcome it score 80 or more and are analysed first. Auto-apply still checks the score without the boost against its minimum.
- Add **Other directions** to your profile for fields you want to move into, such as cyber security. Radius searches for their job titles, lifts those jobs in your list, focuses the CV on transferable work and writes a cover letter that explains the change. You can switch the direction on the preparation page.
- Add **Letter topics** to your profile for knowledge only some employers ask for, such as working with AI. Cover letters mention it early when the job asks for it and leave it out otherwise.
- Find the websites and job feeds of employers that are known only from job postings, such as those on Arbeitsagentur. Radius reads company emails and links in the posting and checks the site's imprint before using it.
- Resolve direct employer application URLs and structured contact details for Arbeitsagentur jobs from API metadata, matching direct-feed vacancies in the same vacancy group, or browser-linked URLs.
- Draft grounded answers for extra employer application form fields (`POST /api/v1/profiles/{profile_id}/jobs/{job_id}/form-answers`) with Du/Sie tone detection and a quick-answer box inside the browser handoff panel.
- Pre-inspect direct public employer application forms during document preparation (and on demand via **Scan employer form**) to pre-draft grounded answers for custom fields without blocking CV or cover letter generation.
- Add a thin Chrome MV3 companion extension downloadable from Settings (`/downloads/radius-application-companion.zip`) for one-click profile autofill, PDF attachment, grounded answering of extra form fields, linking browser-resolved employer URLs back to Radius, and marking jobs applied.
- Read German tech jobs from GermanTechJobs and Arbeitnow by default, and look for the websites and job feeds of the employers they name.
- Get an email as soon as the documents for a top match are ready.
- Review missing job keywords that match your CV or profile, and allow grounded updates to the CV skills section during tailoring. Radius checks the wording again after AI edits and flags omissions for review.

### Changed

- The daily auto-apply limit can be set up to 100. It counts only applications Radius actually sent, not those that need review.
- Auto-apply uses the employer's website first and emails an application only when there is no working application form. CAPTCHAs, logins and missing facts now wait in To review instead of switching to email.
- Applications waiting for your review no longer block auto-apply planning. They have their own limit of at least 25.
- Feeds that recently added a match are scanned every 2 hours. Documents for top matches are prepared first, and two sets run at once while enough AI quota is left.
- HTML job lists are read across their result pages. The feed cleanup command also retires result pages, filtered searches and duplicate postings.
- Application preparation now highlights one context-sensitive next action, opens ready jobs directly on their recommended submission tab, flushes unsaved draft edits before sending, defaults the mobile browser handoff sheet open on narrow screens with pre-warmed PDFs, and restores one-tap Mark as applied in Journey rows.
- German applications use formal `Sehr geehrte Frau` / `Sehr geehrter Herr` salutations when a contact's gender is stated, and cover letters report concrete work without behavioral narration, forced transfer bridges, or relocation offers on remote jobs.
- Matching v3 surfaces mandatory-skill coverage counts with a bounded score penalty and `possible` tier cap when most must-haves are unverified (keeping jobs eligible), excludes education from professional work-domain scoring, factors in years of experience and larger junior-to-senior gaps, and applies live Journey dismissal/progress feedback.
- Profiles support an optional `house_number` field across the UI and form filler, and Auto-apply settings highlights empty ATS-critical profile fields (`postal_code`, `house_number`, `birth_date`, `notice_period`).
- Journey is an inbox-style list. Each row shows match score, document status, auto-apply state, matched emails and the last application to the same employer. Rows expand in place or preview beside the list, and a swipe left dismisses a job. Changed rows are marked like unread mail, and the page returns to where you left it. Each job says who moved it into its stage. Shortlist is now called To apply. Weekly goals, momentum and Today's focus are removed.
- The documents section regenerates in place with live status, opens PDFs directly and copies paste-ready application text.
- The job preview shows document status first across its full width, with a prominent button to generate missing documents.
- Explore uses the same list for jobs that are not in your Journey yet, ordered by stored match score. Sorting by match no longer falls back to discovery order.
- Database queries for Journey, Explore, job details, momentum, analysis progress, and stage updates use targeted PostgreSQL indexes, scalar projections, deferred-join pagination, and shared vacancy-group lookups to avoid N+1 and full-inventory scans.
- Matching defaults to GPT-6 Luna through ChatGPT. Select local models explicitly in Settings. A CEFR level shortfall lowers the score while keeping the job visible.
- Missing jobs close after two complete scans at least 48 hours apart (`JOB_CLOSE_MIN_MISSING_HOURS`). Before, a feed scanned every 2 hours could close a job the same day. Partial inventories cannot establish that a vacancy disappeared.
- Jobs that auto-apply needs you for stay in To review when scores change, and missing ones are restored. Journey entries also stay while a job is analysed again or your profile is rescored.
- Arbeitsagentur jobs in Journey and single-vacancy pages now close once their own page is gone.
- Background workers skip unchanged records and retry transient database failures without repeating completed crawls.

### Fixed

- Cover letters open with one true detail that is linked to the job instead of a general belief or an unrelated hobby. Work experience comes first, and a study project opens a letter only when nothing else fits. Custom application instructions reach the writer in full, up to the 5,000 characters the profile form accepts.
- Journey and auto-apply stay in sync. Starting an application yourself moves the job to In progress and out of the auto-apply queue. Marking a queued role Not interested also updates Journey. Unsent queue entries are cleared when the posting closes or disappears, or when Journey or your sheet already tracks the role.
- Auto-apply now requires explicit application intent or an employer-domain recruiting mailbox before unattended email sending, checks global email bans before accepting addresses, verifies recipient-to-salutation consistency and posting-requested salary/start date/reference codes, sends explicit empty attachment lists cleanly, uses 16-character ATS-compatible account passwords, clicks final submit at most once, preserves files on multi-file inputs, reads Shadow DOM and React Select controls, detects FriendlyCaptcha and Cloudflare challenges accurately, and skips email fallback when a browser run reports a gone, unclear, or ineligible posting.
- Cover letters now receive whitelisted contact metadata, unmatched career evidence, noted skill proof, real `Arbeitgeber:` employer names, and posting reference codes; respect explicit document-language requests (`CV … auf Englisch`) and portal-only email bans; clear resolved high-severity grounding findings after accepted edits; block CV copy-paste, duplicate employers, and 2-page PDF overflow; and avoid misdetecting Dutch/Swedish postings as English or greeting policy headings (`Scam Awareness`).
- Bounded document parsing, browser reuse and indexed work selection reduce memory and disk pressure during discovery.
- Matching discards stale results after profile edits. Document preparation checks generated claims against CV evidence.
- Application reservations cover duplicate listings. Ambiguous sends remain pending manual resolution. Inbox processing commits each message with its effects and cursor.
- Corrected DOCX import fallback, mailbox cleanup and recovery from worker settings failures.

### Removed

- The browser add-on and legacy matching pipeline.
