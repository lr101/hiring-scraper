# Architecture

Radius discovers German employers, finds their public career pages and job feeds,
keeps those postings current, and ranks them against a saved profile. It also
tracks applications and can prepare application documents through a connected
ChatGPT subscription. This page describes how the pieces fit together; the
[README](../README.md) covers setup and user-facing behavior.

## Processes

One application image runs every process. Compose starts each as its own
container (`docker/entrypoint.py --api` or `--worker <module>`); in local
development, run the same modules with `python -m hiring_scraper.app.<module>`.

| Process | Module | Responsibility |
| --- | --- | --- |
| Migrations | `--migrate` | Prepares the database role and applies Alembic migrations before anything else starts. |
| API | `app.api` | FastAPI HTTP API and the built React frontend. Reads cached data only; it never crawls or runs model inference inside a request. |
| Feed worker | `app.worker` | Leases due job feeds one at a time, fetches them, and saves new, changed and closed postings. Seeds the default RSS sources. |
| Discovery worker | `app.discovery_worker` | Runs search-area campaigns: finds employers from OpenStreetMap, resolves missing homepages, and discovers career pages and ATS feeds. |
| Search snapshot worker | `app.search_snapshot_worker` | Rebuilds materialized job-search snapshots so browsing does not wait for ranking, and backfills stale precomputed Germany/state job scope columns (`job_location_scope.py`) in bounded batches. |
| Semantic search worker | `app.semantic_search_worker` | Hosts the pinned local multilingual E5 embedding model and indexes companies and jobs. |
| Job analysis worker | `app.job_analysis_worker` | Drains the job analysis and pair evidence queues with the model selected in Settings: GPT-6 Luna through the ChatGPT subscription, or the local `llm` and `llm-reranker` containers, or the same models on a laptop GPU in the VPN while it is enabled and online (parallel calls plus a second evidence thread; see `docs/local-models.md`). No automatic fallback between Luna and local. |
| Model containers | `llm`, `llm-reranker` | llama.cpp servers for the pinned Qwen3.5-4B (posting analysis) and Qwen3-Reranker-0.6B (CV evidence checks). CPU only. Optional `local-models` compose profile. |
| Profile match worker | `app.profile_match_worker` | Scores profiles against jobs from stored analyses and evidence (no inference), rebuilds stale matches, re-checks the scrape-time filter after profile edits (`app.scrape_filter`), and runs bounded background cleanup (`app.cleanup`). |
| Application preparation worker | `app.application_preparation_worker` | Runs inference and PDF rendering on separate threads with independent PostgreSQL queues. |
| Auto-apply worker | `app.auto_apply_worker` | Imports the optional manual-application Google Sheet, polls the optional read-only IMAP application inbox every 5 minutes, plans eligible non-LinkedIn candidates, prepares AI documents/PDFs, and sends at most one application per cycle (opt-in, dry-run by default, synchronous commit before send). |

PostgreSQL (with PostGIS and pgvector) is the only database. Development and tests use
the same migrated schema and the same workers as production; requests never match,
prepare documents or build search snapshots inline.

## Data flow

```mermaid
flowchart LR
    Area[Search area: city/radius, state or Germany] --> Disc[Discovery worker]
    OSM[OpenStreetMap / Overpass] --> Disc
    Disc --> Sites[Homepage verification<br/>Wikidata, email domain, optional search]
    Sites --> Careers[Career page + ATS discovery]
    Careers --> Feeds[(Job feeds)]
    Manual[Job feeds page<br/>HTML, browser, RSS, ATS, BA] --> Feeds
    Feeds --> FeedWorker[Feed worker]
    FeedWorker --> Jobs[(Jobs + locations)]
    Jobs --> Analysis[Job analysis worker<br/>LLM + reranker containers]
    Semantic[Semantic search worker<br/>E5 embeddings] --> Analysis
    Analysis --> Match[Profile match worker]
    Jobs --> Match
    Match --> Journey[Journey and job detail]
    Jobs --> Snap[Search snapshot worker] --> API[API + frontend]
```

## Code layout

- `hiring_scraper/` — source adapters and pure logic that does not depend on the database:
  - Fetching: `http.py` (bounded, paced, SSRF-checked requests), `crawl_policy.py`,
    `challenges.py` (bot/CAPTCHA detection, never solved), `browser.py` (headless Chromium).
  - Discovery: `location_discovery.py`, `website_discovery.py`, `osm_websites.py`,
    `discovery.py`, `pages.py`, `geography.py`.
  - Job extraction: `ats.py` (Greenhouse, Lever, Personio, Ashby, Recruitee,
    SmartRecruiters, RSS/Atom), `html_jobs.py`, `regional.py` (BA Jobsuche).
    `description.py` turns every source's description into structured plain text
    (headings, paragraphs, `- ` bullets) and the job page's display blocks;
    `postings.py` merges rows that share a posting id before the workers save them.
  - Matching: `job_analysis.py` (posting lines, LLM prompt and grammar, grounding of quotes),
    `matching_v3/` (CV evidence units, reranker evidence, additive scorer and calibration),
    `gates/` (eligibility: language, work permit, on-site, excluded titles, credentials),
    `requirements.py` (sentence scoping), `matching.py` (job enrichment and skill vocabulary for
    display) and `semantic_matching.py` (pinned E5 model identity). `election_data.py` supplies
    optional city context.
- `hiring_scraper/documents/` — database-free CV and letter schemas, marked TeX and
  DOCX import, marked-text projection, evidence, grounding and editorial checks.
- `hiring_scraper/app/` — persistence, API routers, workers and application preparation.
  `models.py` is the schema; changes ship as Alembic migrations in
  `app/migrations/versions/` (plus the rollback-safe step in `docker/entrypoint.py`,
  which `scripts/dev/migrate.py` and the test harness apply too). Write sites declare source changes through
  `source_changes.py`, which invalidates caches, queues rematching and publishes search generations. Routers live beside their domain: `journey.py`
  (stages, Journey list, momentum), `focus.py` (Today's focus), `profiles.py`,
  `companion.py`, `application_documents_v2.py`, `apply_sessions.py` (live Codex form filling), `auto_apply_api.py` (auto-apply settings, sheet import and ledger); `api.py` keeps search, companies,
  feeds and discovery.
- `frontend/` — React + TypeScript + Vite single-page app.
- `extensions/application-companion/` — Chrome extension that fills application
  forms from a saved profile. It never submits a form.
- `runtime/codex/` — pinned Codex CLI bundled for ChatGPT subscription access.
- `fixtures/` — sanitized data for the seed command, CI smoke test and manual demos.

## Application preparation

The applicant confirms the imported base CV in the chosen language. The profile
stores the structured source in `ProfileCV.variants[language].document` alongside
marked text for the matcher and companion. The editor and bundled Vite
`print.html` entry use the same React document views. The editor includes an
inline review panel that steps through AI changes with word diffs, versioned
source citations and unit findings, saving acceptance in the document JSON while
excluding review metadata from rendered PDFs. Chromium loads the print
bundle through intercepted local assets, verifies the extracted PDF text and
reports page fill and overflow. Preparation uses these observations in Full review.
Editorial heuristics pass through to review as findings. Structural violations,
high-severity grounding checks and unsupported CV qualifiers can trigger retries.

| Table | Key and purpose |
| --- | --- |
| `application_document_preparation_tasks` | Profile and job. One active inference task per pair, with kind `prepare` or `revise`, lease, attempts, retry timestamp and input-digest checkpoints. |
| `application_documents` | Profile, job, kind and version. Stores the document JSON, findings, provenance and staleness. Keeps the latest 20 versions per kind. |
| `application_document_renders` | Document key and template. Stores verified PDF bytes, page count and checks. |
| `application_render_tasks` | Document key and template. Tracks the independent render lane, with a claim time, lease token and failure code. |

Preparation publishes the CV and letter as the stages complete. A revision returns
a suggestion for explicit acceptance. Automatic preparation uses the same queue
for high-ranked New jobs once the base CV is confirmed. Inference retries
transient task failures after two and ten minutes, for up to three attempts.

A PDF download returns a cached version or queues a render and returns 202.
The worker's dedicated render thread runs independently of inference. Transient
render failures retry after 15 and 60 seconds. Applicants can retry an exhausted
export from the editor.

Removing the base CV clears the profile's inference tasks and document versions,
including each version's render task and cached PDF by cascade. The companion
fills saved profile facts and can capture employer form questions. See the
[application preparation guide](application-preparation.md).

### Apply sessions

`apply_session.py` runs one headless Chromium per session on its own asyncio
thread inside the API process. The API runs a single uvicorn process, so the
in-memory registry is authoritative. A CDP screencast feeds JPEG frames to
`/api/v1/apply-sessions/{id}/live`, a WebSocket that also carries the viewer's
clicks, wheel and keys. Codex runs as `codex exec` (`codex_runtime.run_tool_agent`)
with shell, web and browser features disabled. Its only tools come from
`apply_mcp.py`, a stdio MCP server that forwards calls over a private Unix socket
to the session. Tools act by element ref from `observe`, by visible text
(`click_text`), or browse the site (`navigate`, `go_back`, `switch_tab`, `scroll`).
The session logs each action and enforces the guards: final-submit controls on a
filled form are refused, Enter in a filled text field is refused, and while Codex
drives, non-GET navigations are aborted unless they directly follow a click or
key the guard approved (the next tool call closes that window). Requests to non-public addresses are always aborted.
The request handler reads the profile, documents and cached verified PDFs once;
the session never touches the database.

## Auto-apply

`app.auto_apply_worker` (service `auto-apply-worker`, migration `0054_auto_apply`) automates
well-matching non-LinkedIn applications by email and creates "Open to complete" reminders for
web-form jobs while leaving very-fitting roles (`match_score >= manual_score`) to the applicant
(see [auto-apply spec](auto-apply.md)). Auto-apply runs no browser automation in v1 (interactive
Apply Prep on the job page is separate). It is disabled and in `dry_run` mode by default.

- **Manual-application sheet:** `auto_apply_sheet.py` converts public `docs.google.com` Google Sheets
  links to CSV exports, fetches them through the SSRF-checked HTTP client, and discards every
  unrecognised column (notably `Notes / Salary`) at parse time. Rows replace `external_applications`
  atomically, match Radius jobs by normalized URL or company key + title, update untouched Radius
  stages without overwriting explicit decisions, and contribute unmatched dated applications to
  Journey momentum without double counting.
- **Never apply twice:** `auto_applications` enforces a unique partial index on
  `(profile_id, vacancy_key)` where `mode = 'live' AND (state <> 'skipped' OR send_attempted)`,
  and `auto_apply_send_receipts` records one profile-independent receipt per `job_id` in the
  vacancy group (tagged with `claim_token`) in the same authorising commit (and when a `form_ready`
  row is marked `sent`) so never-apply-twice survives profile replacement and vacancy-group merges
  (squashed migration `0054_auto_apply`); closed-job cleanup (`app/cleanup.py`) never removes a job
  referenced by `auto_apply_send_receipts.job_id` or `auto_apply_notified_jobs.job_id`, preserving
  their vacancy identity rows across profile replacement and pruning; deleting the profile also
  resets `auto_apply_settings` to
  `enabled = false, mode = 'dry_run'` in the same transaction while preserving receipts and
  reservations. Live mode requires the server env gate `RADIUS_AUTO_APPLY_LIVE=1` (otherwise
  `PUT mode='live'` returns 409 and the worker leaves live rows untouched). Radius never opens
  employer pages or submits web forms in v1: before every live email SMTP send (using a single
  `server.auth()` attempt with `PLAIN` preferred over `LOGIN`, never `SMTP.login()`), the worker
  follows the lock order (`auto_apply_authorise` advisory lock `(85793011, 12)` → non-blocking
  `vacancy_identity_writer` advisory lock `(85793011, 6)` — deferring `vacancy_index_busy` for 1
  minute if busy, otherwise held until receipt commit — → settings → ledger rows →
  `job_applications` rows), re-verifies settings, eligibility via the unified
  `resolve_channel` (deferring live email with `sheet_stale` and `next_attempt_at = now + 15 min`
  when a configured sheet has never succeeded, failed its latest import, or is older than
  `max(2 × interval, 6 h)`, while keeping the last good rows in effect), reservation
  target/channel/company, and fail-closed document freshness, and commits `state = 'sending'`,
  `send_attempted = true`, `claim_token`, `sending_started_at`, and the per-job send receipts
  synchronously (rolled back by `claim_token` on proven pre-DATA aborts, even if the ledger row is
  gone). All final writes fence on `claim_token`; startup and periodic recovery mark only `sending`
  rows older than 45 minutes as `uncertain` and never auto-retry. For web-form jobs in both modes,
  the worker opens no browser and marks the row `needs_manual` (`form_ready`) once documents are
  ready; when `settings.enabled` is true (in either `dry_run` or `live` mode), it rechecks
  receipt/Journey/sheet/company-block state and reserves each job in `auto_apply_notified_jobs`
  (`ON CONFLICT DO NOTHING`, independent of the ledger), then sends a batched digest reminder email
  (up to 20 per cycle, fenced 15-minute lease, 60 s SMTP budget with a single `server.auth()`
  attempt where a late 250 reply to `DATA` marks `notified` by token, post-DATA errors keep
  `reserved` for re-send after the lease, and pre-DATA errors delete the reservation by token and
  back off up to 5 attempts from failure time) to `RADIUS_AUTO_APPLY_NOTIFY_TO` when configured. The
  live daily quota is enforced and counted only for `channel = 'email'`; `form_ready` rows are
  never deferred by quota.
- **Channels and credentials:** SMTP credentials, `RADIUS_APPLY_FROM`, and
  `RADIUS_AUTO_APPLY_NOTIFY_TO` (the user's own trusted mailbox) come solely from environment
  variables (`RADIUS_APPLY_SMTP_*`, `RADIUS_APPLY_FROM`, `RADIUS_AUTO_APPLY_NOTIFY_TO`) and are
  never stored, logged or returned by the API (which reports only `configured` booleans). Auto-apply
  never opens employer pages in v1.
- **Application inbox (phase 2, in migration `0054_auto_apply`):**
  `auto_apply_inbox.py` and `app/auto_apply_inbox.py` poll the dedicated mailbox every 5 minutes over
  TLS using strictly read-only IMAP (`EXAMINE`, `RFC822.SIZE`, `INTERNALDATE`, `BODY.PEEK[]` only;
  never `STORE`, `EXPUNGE`, `MOVE`, `COPY`, or `APPEND`) with env-only credentials
  (`RADIUS_APPLY_IMAP_*`, user/password defaulting to SMTP) and category-only IMAP errors. Polling is
  bounded (50 messages/cycle, 60 s budget, 5 MB `too_large` header-only quarantine, 200 MIME parts,
  `unparseable` quarantine so cursors pass permanent parse failures while stopping at transient fetch
  failures), persists `(account_id, folder, uidvalidity, last_uid)` together only on success (the
  account id is a hash of host, port and username; another account starts a fresh cursor), and
  identifies a message by `(account_id, folder, uidvalidity, uid)` within one mailbox generation and,
  across a `UIDVALIDITY` change, only by an equal SHA-256 of the complete raw message (`raw_sha256`,
  never across accounts) for UIDs up to the persisted rescan boundary (`rescan_boundary_uid`; rescanned mail that does not merge is review-only,
  `rescan_unverified`, and later UIDs never merge; the generation, boundary and `SEARCH SINCE` date
  are committed before any message is fetched, the date filter applies only up to the boundary, and
  one poll runs at a time under the session-level try-lock `(85793011, 15)` on its own unpooled
  connection, skipping as `poll_busy` otherwise), while flagging a repeated `Message-ID` for review. Attachments, forwarded `message/rfc822`/`message/global`, `text/rfc822-headers`,
  and non-first `multipart/report` subtrees are never read into text; snippets come only from the first
  top-level text part and are cleared after 180 days by `app/cleanup.py`. Automatic effects run only on
  strong identity (exact 5.x.x failed DSN matching original `Message-ID` + `Final-Recipient`, unique
  reply chain over live rows and manually completed `form_ready` rows marked as `sent` in any mode
  while excluding dry-run email previews, or non-generic/non-ATS registrable domain with one active
  application at that company); digest suppression requires an exact single `Message-ID` header
  matching `auto_apply_notifications` across all parse paths including headers-only; ATS,
  company-name, and title tie-break matches stay weak/review-only, and auto-submitted,
  list/bulk, out-of-office, own-`From`, `METHOD:CANCEL`, and delay DSNs have no effect. Quote-stripped
  DE/EN/ES rules require affirmative interview/offer wording (guarded against conditionals and negations).
  Stage writes take Journey's lock sequence and re-read under it (automatic `interview`/`rejected` only
  from `waiting_for_reply`/`automated_application`), sheet sync never lowers stage rank, bounces preserve
  `send_attempted` daily-limit counts, undo verifies `effect_record` timestamps, deletes only its own
  momentum event id, never restores `sending`, and suppresses focus alerts; all mailbox-data API
  responses send `Cache-Control: no-store` (see [application inbox spec](auto-apply-inbox.md)).

## Invariants

- **Closure only after complete scans.** A job closes only when a successful,
  complete scan omits it. Failed, blocked, partial, rolling or geographically
  filtered reads never close jobs. A reappearing job reopens the same record.
- **Untrusted URLs.** Source URLs are restricted to public HTTP(S) hosts; each
  redirect is rechecked, and response size, redirects, time and request counts are bounded.
- **No access-control evasion.** The scanner identifies itself, paces each origin,
  honors `Retry-After`, and stops on bot challenges or logins.
- **Separate company and job geography.** Companies match an area by their
  mapped establishment; jobs match by work location or explicit remote eligibility.
  City and state searches show these independently.
- **Provenance over guesses.** Homepages, employers and locations keep their source
  evidence; unknown values stay unknown. A shared domain alone does not merge employers.
- **Reads never infer.** API requests use cached matches; local model inference (job analysis,
  evidence checks, embeddings) and application drafting run in workers, outside database
  transactions, and publish only if inputs are unchanged. The job detail API reads the
  posting analysis and its queue state independently of the profile match.
- **One profile.** Radius serves one person. A unique index on a constant
  (`uq_user_profiles_single`, migration `0053`) allows one `user_profiles` row, and
  `POST /api/v1/profiles` returns 409 once it exists. Per-profile tables keep their
  `profile_id` columns, so existing data and queries stay valid.
- **Profile data stays private.** Application prompts use saved career facts, not inferred
  abilities; profile photos are never sent to the model.

## Concurrency model

Several processes write to the same PostgreSQL database. Keep these rules when adding writes:

- **Sources lock only source rows.** Feed, discovery and enrichment writers lock the job
  rows they change, in id order (`models.reserve_job_source_rows`), and never write
  `user_profiles`. The one exception is retiring jobs that have saved Journey stages: it
  holds the owning profiles `FOR SHARE` (through `before_publish`) while closing them.
- **Declare every source change.** After editing jobs, feeds, companies, profiles or
  model outputs, call the matching `source_changes.*_changed()` function before
  commit. It drops caches whose inputs changed and queues rematching. Undeclared tracked
  writes fail tests (strict mode) and log an error in production. Precomputed Germany/state
  location scope columns (`job_location_scope.py`) fall back to live predicates when the
  version is stale or a dirty mark exists. A change to `jobs.location_text` clears the
  version in that row's update. Structured location edits enqueue a mark per job and
  transaction in `job_location_scope_dirty`, which has no foreign key to jobs. The
  snapshot worker recomputes scopes and clears the marks visible in the same SQL snapshot,
  then services queued refreshes between backfill batches.
- **Derived data is rebuilt from queues.** A declared job change is queued in `match_dirty_jobs` and, when its text
  changed or it was never analysed, in `job_analysis_queue`; companies and jobs needing search vectors are queued
  in `semantic_search_refreshes` by database triggers. Published analyses and changed CV evidence units queue pairs in
  `match_evidence_queue`. Workers drain these queues. Only profile-wide scoring inputs
  (career/matching preferences, `low_afd_vote_share_weight`, `search_area`, CV career facts, or the matcher version)
  mark a whole profile stale via `_profile_index_version`.
- **Presentation defaults avoid full rebuilds.** Changing only `matching_defaults.min_match_score` or
  `matching_defaults.include_unknown` does not change `_profile_index_version` or clear `profile_job_matches`; saving those
  fields calls `source_changes.profile_changed(..., presentation_only=True)` (bumping `source_version` to serialize against
  in-flight workers without touching `match_index_version`) and runs
  `reevaluate_profile_new_applications`, which shares `application_match_allowed` with the
  workers, leaves user-decided stages untouched, and defers dirty/stale/legacy rows to `match_dirty_jobs` (`ON CONFLICT DO
  NOTHING`).
- **One match computation, single-snapshot reads, and version-stamped explanations.** Indexers (`job_search.py`) and
  read fallbacks (`search_snapshots.py`, `journey.py`) share `match_compute.compute_match` (gates + stored analysis and evidence).
  Every `profile_job_matches` upsert stores a JSONB-safe (NUL/surrogate/non-finite stripped) `explanation` bounded to
  `<= 16 KiB` on the final `json.dumps(..., allow_nan=False)` wire bytes (including `requirement_observations` and
  `local_context.city_election_results`), stamped with internal provenance `_stamp` (`job` revision and `sem`, the analysis and evidence hashes;
  stripped before returning) and `score_version` (`current_score_version()`) with
  `explanation['score'] == match_score`. Read paths validate `profile_job_matches`, `match_dirty_jobs`, `user_profiles`
  and the `job_analyses`/`match_evidence` hashes
  in ONE consistent SQL statement (`load_stored_match_snapshots`) for only the displayed `(profile_id, job_id)` pairs,
  loading model output payloads only on fallback. Indexed search treats a missing `profile_job_matches` row as an
  authoritative `profile_conflict` only when the profile index is current and the job is not dirty, and recomputes via
  `compute_match` otherwise. Journey keeps rank and card score consistent, local-only: stale/dirty rows with a faithful
  stored explanation render the same ranked stored card flagged `'refreshing': True` (with `matching_pending = True`);
  rows without a faithful stored explanation keep their stored rank order — rendering a neutral `'refreshing': True`
  card from the stored rank (or no score card when unranked) instead of recomputing or re-sorting on the displayed page,
  while the profile match worker supplies the local explanation.
- **Profiles are versioned, not locked by publishers.** Profile edits bump
  `user_profiles.source_version` (through `source_changes`). Publishers of per-profile data
  record the versions when they start, compute without locks, then call
  `models.hold_profiles(session, {id: version}, wait=False)` before their derived writes.
  It holds the rows `FOR SHARE` (publishers run side by side; edits wait) and raises
  `ProfileIndexChanged` if a version moved or an edit is in flight; the work is retried.
  The match worker passes expected versions.
- **Lock order is jobs → profiles → derived rows.** Lock affected job rows first
  (`reserve_job_source_rows`), then hold profiles, then write matches or Journey rows.
  Profile editors write the profile row before derived rows, so neither side
  can deadlock. Hold exclusively (`exclusive=True`) only to write the profile row itself.
- **Preparation publishes with a fenced lease.** Inference renews its six-minute
  lease through stage/checkpoint updates and periodic worker checks. Publication
  holds the job and profile before the task row and verifies the lease token
  and task ID before updating document versions. Retry waits keep the task active
  until its next claim time. The render lane takes the document version before
  the render task, verifies its two-minute lease token and publishes PDF bytes
  against that exact version and template.
- **Document versions use compare-and-set.** An editor saves against its observed
  version. If another writer wins, the API returns 409 and the editor keeps the
  local text. Preparation publishes over the version it started from or a
  version it published itself. Otherwise it keeps the generated document with
  the task so the applicant can review and adopt it explicitly. Input changes
  during inference mark the result stale. CV saves and profile changes can mark
  existing versions stale. CV removal takes the profile row before clearing
  tasks and document versions, so expired workers cannot recreate them.
- **Retry contention, don't discard work.** Wrap persistence of expensive results in
  `database.retry_transient()`, and log loop failures with `database.log_worker_failure()`
  (one warning line for contention, a traceback for bugs).
- **No unbounded periodic scans.** Poll loops must do O(batch) work when idle. Backfills
  use bounded id windows and stop once complete; the job analysis worker only reads its
  own queues, so an idle cycle costs O(1).
  `tests/test_postgres_idle_cost.py` measures every worker's idle cycle at two inventory
  sizes and fails if its cost grows; add new poll loops to it.
- **Claims read a bounded window, never the inventory.** Discovery claims take up to
  `CLAIM_WINDOW` of the oldest due companies from `ix_companies_discovery_due` (the
  `IS NULL` and `<= now` halves as separate index ranges), then rank and lock inside
  that window with `FOR UPDATE SKIP LOCKED`, claiming a whole batch per transaction.
  Office aliases are canonicalized on the claim path and moved strictly past `now`;
  parked companies' national tasks are skipped by a rate-limited keyset sweep.
  `tests/test_postgres_discovery_claim_cost.py` fails if a claim's cost grows with the
  company inventory or the campaign queue.
- **One bounded browser pool per process.** `browser.py` runs at most
  `BROWSER_RENDER_SLOTS` long-lived threads, each owning one Playwright driver and
  Chromium (the sync API is thread-bound). Crawl threads hand renders to it and wait,
  so the number of Chromium processes does not depend on crawl threads or batches.
  Idle browsers close; a timed-out render stops using the caller's client.
- **Only markup reaches the HTML readers, and they stay linear.** Discovery records
  PDFs, images and archives as `document` pages without parsing them. The tree
  parser nests at most 512 deep, and per-element text caches are capped.
  Whole-subtree copies grow with depth × page size, and one broken page can
  exceed a worker's memory (`tests/test_discovery_memory.py`).
- **Workers back off and stop on time.** Empty polls stretch towards
  `*_IDLE_POLL_MAX_SECONDS`; database failures (restart, recovery mode) back off
  exponentially with jitter up to two minutes. After SIGTERM a worker stops claiming
  and exits within `WORKER_STOP_GRACE_SECONDS`; leases recover abandoned work. Stale
  campaign tasks are requeued only after their company lease expired, and a task whose
  run was already saved is finished from that run. See `docs/operations-slow-disk.md`.

## Scrape-time filter

`app.scrape_filter` applies the profile's deterministic filters while postings are
saved, so postings the profile can never see do not reach the expensive stages
(LLM analysis, CV evidence, match rows). Only rules that already hide a posting from
Journey are used, so nothing visible changes:

| Verdict | Rule |
| --- | --- |
| not stored | A **new** posting whose every stated workplace is outside `RADIUS_ANALYSIS_COUNTRY` (default `DE`) and that is not open to remote work from it. It still counts as seen, so the closure rule is unchanged; stored postings are never dropped. `INGEST_SKIP_FOREIGN_ONLY=0` keeps them. |
| `foreign_only` | The same rule for a posting already stored. |
| `expired` | Its stated deadline (`validThrough`) has passed. |
| `gated_out` | The eligibility gates (excluded title terms, explicit language, location or work-permit conflicts) hide it. |
| `outside_area` | The profile set a local search area (not a country- or state-wide one) and the posting is outside it after the unknown-location fallback Journey uses. |

Verdicts live in `job_filters` (one row per filtered posting, written in
`source_changes.jobs_changed`), never on the wide `jobs` row. A filtered posting is
not queued for analysis or evidence (every queue writer, including the analysis
worker's startup reconcile, uses `scrape_filter.visible_clause`), leaves the analysis queue, and is retired from
`profile_job_matches` like a closed one, unless the user saved or progressed it
(or asked for its analysis). The job page still scores it live when opened. Browse
search and semantic vectors are unaffected.

When the profile's filter inputs change (area, excluded terms, gate inputs),
`scrape_filter.reconcile_once` re-checks active postings in 500-row keyset pages in
the profile match worker. It locks and rewrites only postings whose verdict moves.
Widened postings are rematched within minutes and queued for analysis like any
other posting: only while fresh (14 days) or once the user saves one. A posting
un-hidden after its freshness window therefore shows without an analysis until saved.
Idle, it costs two single-row queries; edits that leave the filter inputs alone
finish without a sweep. A feed or company edit that affects matching marks the
location verdicts (`foreign_only`, `outside_area`) of its postings for a re-check
(`job_filters.spec_hash = ''`, found through a partial index), because the area
check falls back to the company's country and state; the sweep re-evaluates them
in pages. Each verdict records the spec hash it was computed under. For 15 minutes
after a sweep completes, verdicts with an older hash are re-checked, which catches
an ingestion that loaded the profile before an edit and committed after the sweep.
The `foreign_only` reason (and tier 1) is stricter than the board's country search:
a remote posting counts as abroad only when every stated restriction resolves to
other countries, so "Europe" or "EMEA" keeps it. `SCRAPE_FILTER=0` ignores stored verdicts at once, and the next sweep
removes them; switching it back on sweeps again.

## Cleanup

`app.cleanup.cleanup_once` runs in the profile match worker every
`CLEANUP_INTERVAL_SECONDS` (900 seconds). A full deletion batch shortens the
next interval to `CLEANUP_BUSY_SECONDS` (30 seconds), as does a sweep with more
pages left to read, so whole-table queue sweeps finish in hours rather than days. Short transactions use
`pg_try_advisory_xact_lock(85793011, 10)` and skip rows held by other writers.
Migration `0051_cleanup_indexes` supplies the retention and foreign-key indexes.
Where eligibility depends on other tables, an indexed keyset window bounds the
rows examined before those checks. Each window wraps at the end to revisit
contended rows and newly eligible data. The worker logs failures and retries on
a later tick. Shutdown stops the worker from starting another cleanup batch.

| Category | Default retention | Batch limit | Eligibility |
| --- | --- | --- | --- |
| Closed jobs | `CLEANUP_CLOSED_JOB_DAYS` (30 days) | 200 | Only untouched inactive postings with a closure timestamp. Cleanup locks candidates and rechecks their applications, momentum events, documents, tasks and vacancy links before deleting. It clears scope marks and declares the deletion through `source_changes.jobs_changed` to invalidate search snapshots. |
| Feed scan runs | `CLEANUP_SCAN_RUN_DAYS` (14 days) | 500 | Finished runs. The newest `GONE_FEED_CONSECUTIVE_SCANS - 1` HTTP responses per enabled feed are retained for 404/410 detection. |
| Discovery campaign tasks | `CLEANUP_DISCOVERY_CAMPAIGN_DAYS` (14 days) | 500 | Per-company rows from terminal campaigns. Resumable failed Germany maps, rows with running discovery runs, and the campaign summaries used by the UI are retained. |
| Discovery runs | `CLEANUP_DISCOVERY_RUN_DAYS` (14 days) | 500 | Finished runs with no remaining campaign task reference. |
| PDF renders | `CLEANUP_RENDER_DAYS` (7 days) | 500 | Superseded cached PDFs. The newest available PDF per profile, job and document kind survives even when a newer version has no PDF. Requesting a pruned PDF queues regeneration if its document version is still stored. |
| Document versions | `CLEANUP_DOCUMENT_VERSION_DAYS` (14 days) | 500 | Superseded AI versions outside the newest `CLEANUP_DOCUMENT_KEEP_VERSIONS` (3). Versions with render tasks, preparation references, or the newest available PDF are retained, as are user-edited and accepted versions. |
| Preparation and render tasks | `CLEANUP_TASK_DAYS` (7 days) | 500 each | Finished preparation tasks without held drafts and failed render tasks. |
| Search snapshots | Two freshness buckets (30 minutes) for prewarmed snapshots, `CLEANUP_SNAPSHOT_HOURS` (24 hours) for interactive snapshots | 20 snapshots and 500 results | Expire old snapshots for paging and remove their results in batches. Delete the snapshot row once its results are gone. |
| Closed-job vectors | `CLEANUP_CLOSED_JOB_VECTOR_DAYS` (7 days) | 500 | Vectors for jobs that are still closed and have no current or archived feedback status. Reopening queues the vector again when it is missing. |
| Queue rows | Immediate | 500 each | Orphaned `job_location_scope_dirty` marks, inactive `match_evidence_queue` entries, inactive `match_dirty_jobs` entries with no stored match or automatic New application, and analysis queue entries that are inactive, already analysed or past their freshness window and have no priority or user intent. |
| Email snippets | `CLEANUP_EMAIL_SNIPPET_DAYS` (180 days) | 500 | Clears `application_emails.snippet` to `''` for messages received over 180 days ago while preserving metadata. |

`CLEANUP_BATCH_SIZE` sets the flat batch limit and also supplies the job limit
when `CLEANUP_JOB_BATCH_SIZE` is unset. `CLEANUP_SNAPSHOT_BATCH_SIZE` is capped
by the flat limit.

Job deletion leaves all active jobs, momentum events and the jobs they refer
to, jobs with manual or progressed application states (including archived
states), and jobs with edited or accepted documents, active/held preparation
tasks, legacy preparation records, or queued/running render tasks. A vacancy
group anchor survives while another job still belongs to the group. Company
vectors stay indexed.

## Matcher v3

Matching is local and model-based; the static keyword matchers (v1, v2) are removed.
`docs/local-models.md` describes the pipeline. In short: a local LLM lists each posting's
duties and requirements as verbatim, line-cited quotes (benefits and company text are
never items); a local reranker checks each item against the eight closest CV lines (at least three of them work or study bullets), reading
the job's occupation and industry; `matching_v3.score` adds five evidence components,
bounded penalties and a DEV-fitted monotone calibration.

A job without a usable analysis or pair evidence is `pending`: stored with score 0,
never turned into a Journey New card, and shown as analysing. A job whose analysis has no
duties and no scored requirements (title only, unreadable description) is `unscorable`:
score 0, labelled "Not enough text to score", and likewise never a Journey New card. After an edit, the
previous analysis (status `stale`) and evidence stay in use until replaced; evidence
is only joined to the exact analysis revision it was computed for.

Visible language and work authorization flags can deduct up to two points combined.
The matcher hides a job only when it can cite an explicit incompatibility in both
the posting and saved profile. Stored explanations include gate citations, the
contribution ledger and calibration within the same 16 KiB limit. When space is
tight, the projection shortens quotes while preserving contribution totals.

The evaluation (`tests/eval`) scores from recorded model outputs, so CI needs no
models; regenerate them after a model, prompt or query change.

## Testing

Every database test runs on PostgreSQL through `tests/pg.py`: it migrates the database
in `TEST_POSTGRES_URL` once per run (real triggers, generated columns and indexes) and
empties every table before each test. `pg.isolated_engine()` gives migration and DDL
tests a private schema; `pg.run_workers()`, `pg.list_jobs()` and `pg.list_applications()`
drain the worker queues the way production does before a test reads results. Run the
suite with `scripts/dev/postgres-sandbox.sh` (a throwaway local cluster),
`scripts/ci/postgres-local.sh` (an existing local test server) or `scripts/ci/run.sh`. The extension and application browser suite in
`tests/application_companion/` needs `RADIUS_EXTENSION_BROWSER_TESTS=1` and runs as two
CI shards. Node checks for the frontend and extension are listed in `scripts/ci/check.sh`.
The `tests/frontend_*_browser.py` scripts are manual end-to-end checks against an isolated
preview started with `scripts/dev/preview.sh`; they read the preview URLs from
`APPLICATION_TEST_WEB_URL` and `APPLICATION_TEST_API_URL`. `tests/test_postgres_*.py`
cover concurrency, lock ordering and idle worker cost. See the [CI guide](ci.md).
