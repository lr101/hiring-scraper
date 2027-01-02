# Architecture

PostgreSQL with PostGIS and pgvector stores inventory, profile data, work queues and application history. [Compose](../compose.yaml) defines the processes. See [matching](local-models.md), [document preparation](application-preparation.md) and [auto-apply](auto-apply.md) for setup.

## Invariants

- **Closure only after complete scans.** A job closes only when two consecutive complete scans omit it and at least
  `JOB_CLOSE_MIN_MISSING_HOURS` (default 48) passed since the first miss, so a fast scan cadence cannot close a job within hours.
  A feed with a missed job is read in full instead of with a conditional request. Failed, blocked, partial, rolling or geographically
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
- **Reads never infer.** API requests use cached matches; model inference (job analysis,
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
  writes fail tests (strict mode) and log an error in production.

- The matcher may remove automatic To review entries only through `applications.removable_review_entry()`.
  It keeps jobs auto-apply still needs the applicant for. An entry also stays while its new analysis or score is pending.

- Queue derived work in the transaction that changes its inputs. Keep the last usable result until its replacement is ready. Pair evidence belongs to one exact analysis revision. A stale explanation must never describe a different stored score.
- Compute outside transactions. Before publishing, verify source revisions and lease ownership. Hold jobs in ID order, then profiles, then derived rows. If an edit wins, retry from current inputs.
- A preparation worker must verify the task ID and lease token. Preserve concurrent edits as separate drafts. Cache a PDF only for the document version, template and portrait that produced it.
- Commit a send receipt before an external submission. An ambiguous outcome keeps the receipt. Commit inbox effects and cursor advancement together.

- **Retry contention, don't discard work.** Wrap persistence of expensive results in
  `database.retry_transient()`, and log loop failures with `database.log_worker_failure()`
  (one warning line for contention, a traceback for bugs).
- **No unbounded periodic scans.** Poll loops must do O(batch) work when idle. Backfills
  use bounded id windows and stop once complete; the job analysis worker only reads its
  own queues, so an idle cycle costs O(1).
  `tests/test_postgres_idle_cost.py` measures every worker's idle cycle at two inventory
  sizes and fails if its cost grows; add new poll loops to it.

- Bound browser slots per process and parser work per page. Treat truncated input as partial. On shutdown, stop claiming work and let expired leases recover unfinished tasks. Interactive Apply Prep and autonomous website Auto-apply share the bounded `agent-browser` CDP backend and per-session daemon teardown documented in [auto-apply](auto-apply.md#browser-automation-backend-agent-browser-over-cdp).

## Websites of employers found in job postings

Every posting that names an employer creates or reuses a company. An employer without a website is
queued when one of its postings contains a company email or link, or when a web search key is set
(`TAVILY_API_KEY` or `BRAVE_SEARCH_API_KEY`). The discovery worker then reads the employer's recent
active postings (`hiring_scraper/app/employer_leads.py`) and checks each lead against the site itself. A domain
found in a posting also counts when it resembles the company name and its own imprint names exactly that legal
entity as operator. Two different verified domains leave the company unresolved. Recruitment-agency postings, free email
providers, job boards and application systems are never used as leads.

Once a website is saved, normal career discovery crawls it and registers its job feed. The worker
alternates between these employers and mapped companies. It tries each company up to three times.

## Workday feeds

`hiring_scraper/workday.py` reads a Workday board's public search, limited to Germany when the
board offers that filter, up to `WORKDAY_PAGE_LIMIT` pages (default 25) of 20 jobs. Each scan loads
full descriptions for a bounded number of jobs. All `*.myworkdayjobs.com` hosts share one pace and one
`Retry-After`. Filtered reads are `windowed`; a job missing from one closes only after Workday
reports it gone in two scans. Only a full unfiltered read can close jobs by omission.

## Arbeitsagentur feeds

Searches are always `windowed`, so omission proves nothing. Each scan asks the source about up to 10 open
Journey jobs its searches did not return. A 404 or 410 counts as a miss, but only while a job from the
current results still loads. Jobs outside Journey are not checked.

## softgarden, SuccessFactors and onlyfy feeds

- **softgarden:** career sites publish all jobs with descriptions at `/jobs.feed.json`. The read is
  complete when the feed holds as many jobs as it states. Older `*.softgarden.io` pages have no such
  feed and stay HTML feeds. Discovery stores these feeds as `schema_org`, the same identity as a
  feed found through a link on the page.
- **SuccessFactors** (`hiring_scraper/successfactors.py`): only career sites on the employer's own
  domain are read, from `/sitemal.xml`. The feed states no total, so above 500 jobs the site's search
  page must report no more jobs than the feed; otherwise the read is `windowed`. Its expiry dates
  are a rolling 30 days and are ignored. Pages on `career*.successfactors.*` are not read as a feed because
  their `robots.txt` disallows it.
- **onlyfy** (`hiring_scraper/onlyfy.py`): jobs are read from the data in each career page, up to
  `ONLYFY_PAGE_LIMIT` pages (default 25). The read is complete when it found as many postings as
  onlyfy reports. Full descriptions are loaded for a bounded number of jobs per scan.

Discovery recognises these sites on employer domains too, and drops the HTML pages their feed covers.

## Job boards for all of Germany

`hiring_scraper/app/default_job_feeds.json` lists boards that every installation reads. Their postings name an
employer, so the employer's own website and feed are looked up as described above. A board read is a window, so a
posting that is no longer listed is not treated as closed. A scan adds at most 500 new postings and leaves the rest
to later scans, which bounds the ingestion transaction.

- **GermanTechJobs** (`hiring_scraper/germantechjobs.py`): one RSS file of about 14 MB with the newest 2,000 postings,
  read up to 30 MB. Job, employer and salary come from the title. The feed states no workplace, so it is taken from a
  city at the end of the title or from the posting page, for at most 100 postings per scan. Unread postings count as
  "workplace unknown". While some are unread, the feed's `ETag` is not stored, so the next scan continues. The feed renews its dates almost daily, so the first date seen is kept.
- **Arbeitnow** (`hiring_scraper/arbeitnow.py`): the newest 10 pages of the public API. Sister sites abroad and
  postings without a recognisable German workplace are left out.

## HTML posting feeds

Many HTML feeds are a single vacancy's detail page rather than a listing.
`hiring_scraper/feed_pages.py` classifies a page as a **posting** only from its content:
one of its jobs points back at the page, it carries exactly one JSON-LD `JobPosting`
and at most one extracted job, or a listing page in the same crawl links to it as a job.
Two or more distinct job URLs always make a **listing**; URL routes never decide alone.

- **Discovery** folds a posting page into a listing only when it is unambiguous: the page
  has one job and exactly one card of the nearest same-site listing board it was crawled
  from (`page["parent"]` chain) links to it. The posting then only adds details to that
  card, which keeps the listing as its source. Every other posting page stays its own
  feed, so its jobs keep being refreshed. A crawl leaves a retired HTML feed retired while
  the page is still a posting, and re-enables it when the page now lists jobs.
- **Closure ownership.** A complete scan of an HTML-family feed (`html_jobs`,
  `browser_html`, `external_html`, `schema_org`), by the feed worker or discovery,
  counts a missing job only if its `source_page_url` is unset or equals (canonically)
  the feed URL or the scan's final URL. Feed scans record the stable feed URL (not a
  redirect target, which can carry per-request session ids) as each job's source.
- **Gone postings.** When the feed is itself a vacancy's page and is paused after repeated 404 or 410
  replies, that vacancy closes. Jobs that a gone listing linked to stay open.
- **Cadence.** When a scan's content shows a single posting, the read is an expected
  partial one: the feed stays `incomplete`, closes nothing and is rescanned on the
  normal schedule instead of the hourly partial-read retry, including after a 304 reply.

- **Result pages.** `html_jobs` and `external_html` feeds follow the listing's own numbered or
  "next" links on the same path, up to `HTML_LISTING_PAGE_LIMIT` pages (default 10). A read that
  followed pages is always `windowed`. Its jobs are marked `paginated_listing` and never close
  because a scan missed them. They close after their own page answers 404 or 410 in two scans.
  "Load more" buttons and `browser_html` pages are not followed and stay incomplete.
- **Result pages and filtered searches as feeds.** Discovery folds a numbered page into its
  listing, and a filtered search only if the listing already shows all of its jobs.

`hiring_scraper.app.html_feed_consolidation` retires existing HTML feeds that only repeat a
healthy listing feed of the same company: single postings, numbered result pages and filtered
searches. It is a dry run by default and prints a JSON report, including
`duplicate_jobs_to_delete` and the reasons for skipped feeds:

```bash
mise exec -- uv run python -m hiring_scraper.app.html_feed_consolidation
mise exec -- uv run python -m hiring_scraper.app.html_feed_consolidation --apply --batch-size 100
```

A feed is retired (`source_replaced`, disabled, unscheduled, `last_error` names the listing
feed) only if the same company has an enabled, unfiltered listing feed in a healthy state
(`parsed`, `windowed`, `not_modified`, `complete_empty`, `windowed_empty`) that covers it. A
posting needs an active job on a same-host listing that links to it. If the feed has active jobs,
each one also needs exactly one active twin on the listing with the same URL and title. The
twins are then deleted, and the listing's rows keep the earliest first-seen date. Rows never move
between feeds. A feed stays if any of its jobs is referenced by an application or other protected
record. The career page feed is never retired. Feeds with active jobs, result pages and filtered
searches are also kept if you added the company yourself or the feed is filtered. Each
window of `--batch-size` companies (at most 500) commits in one transaction of at most
`--max-feeds-per-transaction` retirements (default 200); rerun the command to resume
after an interruption, since retired feeds drop out and a finished run is a no-op.

It never changes, moves, closes or deletes job rows, never creates feeds and never
retires a feed in favour of another company's listing. Following pagination and merging duplicate job rows
(for example a posting feed's job and the same vacancy on the listing) are deliberately
out of scope: both previously produced false completeness or attached history to the
wrong vacancy.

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
| `gated_out` | The eligibility gates (excluded title terms, explicit location or work-permit conflicts) hide it. |
| `outside_area` | The profile set a local search area (not a country- or state-wide one) and the posting is outside it after the unknown-location fallback Journey uses. |

Verdicts live in `job_filters` (one row per filtered posting, written in
`source_changes.jobs_changed`), never on the wide `jobs` row. A filtered posting is
not queued for analysis or evidence (every queue writer, including the analysis
worker's startup reconcile, uses `scrape_filter.visible_clause`), leaves the analysis queue, and is retired from
`profile_job_matches` like a closed one, unless the user saved or progressed it
(or asked for its analysis). The job page still scores it live when opened. Browse
search and semantic vectors are unaffected.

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
| Search snapshots | 24 hours for the latest compatible prewarmed snapshot, 30 minutes for superseded ones, `CLEANUP_SNAPSHOT_HOURS` (24 hours) for interactive snapshots | 20 snapshots and 20,000 results (in 5,000-row transactions) | Expire old snapshots for paging and remove their results in short batched transactions. Delete the snapshot row once its results are gone. |
| Closed-job vectors | `CLEANUP_CLOSED_JOB_VECTOR_DAYS` (7 days) | 500 | Vectors for jobs that are still closed and have no current or archived feedback status. Reopening queues the vector again when it is missing. |
| Queue rows | Immediate | 500 each | Orphaned `job_location_scope_dirty` marks, inactive `match_evidence_queue` entries, inactive `match_dirty_jobs` entries with no stored match or automatic New application, and analysis queue entries that are inactive, already analysed or past their freshness window and have no priority or user intent. |
| Email snippets | `CLEANUP_EMAIL_SNIPPET_DAYS` (180 days) | 500 | Clears `application_emails.snippet` for messages received over 180 days ago; metadata stays. |

Automatic country directory refreshes wait at least one freshness bucket (15 minutes)
between builds for the same criteria. Interactive requests can refresh sooner.
Refreshes reuse geography and vacancy identities for unchanged
postings from the last compatible snapshot. Each refresh still scans candidates
and resolves duplicate winners across the whole directory. A single transaction
publishes the replacement. Readers can use the previous snapshot for up to 24
hours while the refresh runs or retries.

`CLEANUP_BATCH_SIZE` sets the flat batch limit and also supplies the job limit
when `CLEANUP_JOB_BATCH_SIZE` is unset and the snapshot-result limit when
`CLEANUP_SNAPSHOT_RESULT_BATCH_SIZE` is unset. `CLEANUP_SNAPSHOT_BATCH_SIZE` is capped
by the flat limit.

Job deletion leaves receipted jobs, all active jobs, momentum events and the jobs they refer
to, jobs with manual or progressed application states (including archived
states), and jobs with edited or accepted documents, active/held preparation
tasks, legacy preparation records, or queued/running render tasks. A vacancy
group anchor survives while another job still belongs to the group. Company
vectors stay indexed.
