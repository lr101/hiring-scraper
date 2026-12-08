# Running Radius on a small host with a slow disk

This page covers a host like the one the December 2026 incident ran on: 8 cores and 15 GB RAM. PostgreSQL 17 sits on a 5400 rpm laptop disk, probably SMR. The whole Compose stack runs in one systemd slice with `MemoryHigh=4G` / `MemoryMax=5G`. Workers have `mem_limit: 768m` and 1 CPU, and the database has 1 GB. Career discovery had to be throttled to `CAREER_DISCOVERY_WORKERS=1`. With the fixes below it runs at 4–8. **Per-container memory limits were not raised.**

## What went wrong

| Symptom | Root cause | Fix |
| --- | --- | --- |
| OOM kills of `discovery-worker`, many `chrome-headless-shell` processes | `browser.py` cached one Playwright + Chromium **per thread** in `threading.local`. `process_batch` creates a new thread pool per batch, so every batch left its browsers behind and nothing closed them. | One process-wide pool of long-lived browser slot threads (`BROWSER_RENDER_SLOTS`, default 1, max 4). Crawl threads hand renders to it. Each browser is relaunched after 25 renders and closed after `BROWSER_IDLE_SECONDS` idle; the pool closes at exit. |
| Python RSS 630–665 MB at kill even with one worker | Discovery parsed **every** response body as HTML, including PDFs and other downloads linked from career pages. Byte runs like `<x` open tags that never close (about 900 deep in one 1.5 MB PDF). The job reader kept each element's whole-subtree text (depth × page size), and `_Element.text()` re-cleaned every level. One company's crawl took **4.1 GB**. | `discovery._is_markup` skips documents (by content type, magic bytes or NUL bytes). The page is recorded as `classification: document`. The tree parser nests at most 512 deep, like Chromium, and reads at most 60 000 elements; a longer page is marked partial, so its missing jobs are not closed. Every text reader walks once and stops at the length it needs. The job reader keeps one shared marker for any element text over 2 200 characters. A crawl keeps at most 8 MB of fetched bodies and drops oversized ones. `OriginPacer` forgets idle origins. |
| Heavy disk I/O, statement timeouts | Both discovery claims ranked the **whole** inventory on every poll: about 81 k buffers plus about 50 MB of temp files for the due claim, and about 276 k buffers per campaign claim on a 600 k-company database. The missing-homepage claim sorted every due candidate on every batch. Each national-campaign save held the campaign row exclusively, so saves queued behind each other. Idle workers polled every few seconds. | Claims read a bounded window from new partial indexes (migration `0049`), as index-only scans, and claim in batches. A national campaign continues from its own queue when the due window holds none of its tasks. The homepage claim ranks a 100-row window. Saves share the campaign lock. Paused companies and legacy career pages are swept in rate-limited keyset slices. Idle polls back off to 30 s, and database errors back off up to 120 s with jitter. |
| Slow `SIGTERM`, sometimes `SIGKILL` | Workers finished the whole batch, and Docker's 10 s default then killed them. The database was also killed after 10 s, so the next start ran crash recovery. | Workers stop claiming on the signal and hard-exit 8 s later (`WORKER_STOP_GRACE_SECONDS`). Leased work is recovered when its lease expires. Compose grace is 15 s for workers and 120 s for `db`. |

## Before and after

Measured on a 600 k-company copy of the production schema and on an offline replay of 1 579 captured career-site crawls (`max_pages=12`, `max_depth=3`).

**Browser processes** (4 crawl threads, fresh executor per batch, as in `process_batch`):

| | per batch | after 4–8 batches | after shutdown |
| --- | --- | --- | --- |
| before | +24 processes, +~470 MB PSS | 612 → 2 020 MB PSS | 96 processes left |
| after | flat | 6 processes, 255–268 MB PSS | 0 |

**Python RSS during discovery** (replay, one process, no browser):

| | companies 0–250 | 250–500 | 500–1 579 | worst single company |
| --- | --- | --- | --- | --- |
| before | 145 MB | 822 MB (one company +4.1 GB) | back to ~150 MB | +4 174 MB |
| after | 134 MB | 134 MB | 135–149 MB | below +40 MB |

The same 1.5 MB PDF forced through the HTML reader (a server that labels it `text/html`) used to peak at 3.2 GB in 16.5 s. It now peaks at 53 MB in 1.3 s. `tests/test_discovery_memory.py` holds the reader to 150 MB under `tracemalloc` for a 1.5 MB page of that shape; the old reader needs 677 MB for it.

**Claim queries** (`EXPLAIN (ANALYZE, BUFFERS)`, shared buffers touched):

| query | before | after |
| --- | --- | --- |
| due-company claim | 80.8 k buffers + 6 398 temp blocks (~50 MB), 1.24 s | ~570 for a batch of 8 |
| campaign claim (one company) | ~276 k (paused-skip 123 k, alias scan 28.7 k, main 123 k) | ~2.8 k for a batch of 8 |
| due window, 16 rows | — | 2 462 (3 726 with a 4-day backlog) |
| country window, 16 rows | — | 2 481 (3 759 with a 4-day backlog) |

`tests/test_postgres_discovery_claim_cost.py` checks that the cost stays flat from 3 000 to 40 000 companies.

**Polling**: an idle worker went from one claim every 3 s to at most one every 30 s. With 8 idle discovery threads that is about 16 claim transactions per minute instead of about 160, and each is a few hundred buffers instead of tens of thousands.

## PostgreSQL settings (`compose.yaml`)

Every value can be overridden with the `POSTGRES_*` variables listed in `.env.example`.

- `shared_buffers=256MB`, `effective_cache_size=512MB`, `maintenance_work_mem=64MB`, `jit=off`. These fit the 1 GB container and leave room for connections. `work_mem` stays at its default, because claims no longer sort large sets.
- `checkpoint_timeout=15min`, `max_wal_size=2GB`, `checkpoint_completion_target=0.9` and `wal_compression=lz4` give fewer, smoother checkpoints. That means fewer full-page images, and random writes are spread out. SMR disks suffer most from bursts of random writes. Crash recovery replays at most about one interval.
- `max_parallel_workers_per_gather=0`: parallel workers are extra backends with their own `work_mem`, and parallel scans compete for the one disk head. `shm_size: 128m` replaces Docker's 64 MB `/dev/shm`. If dynamic shared memory runs out, a backend crashes with `SIGBUS` and the postmaster restarts every other backend (exit code 2, below).
- `autovacuum_max_workers=2`, `autovacuum_vacuum_cost_delay=10ms` and `vacuum_cost_page_miss=10` keep vacuum from saturating a single spindle.
- Background workers use `synchronous_commit=off` (`WORKER_SYNCHRONOUS_COMMIT`). Commits no longer wait for an fsync. A database crash can lose the last fraction of a second of worker transactions, and their leases make them redo that work. The API stays synchronous.
- Instrumentation for the next incident:
  - `pg_stat_statements` and `track_io_timing`.
  - Logs for statements over 5 s, temp files over 10 MB, lock waits, checkpoints and autovacuum runs over 30 s.
  - `log_line_prefix=%m [%p] %b %a %u@%d` shows the process id, backend type and application name. Every Radius process connects as `radius-api` or `radius-<worker module>`.

New settings apply on the next `docker compose up -d db`. The `pg_stat_statements` library needs that restart; run `CREATE EXTENSION IF NOT EXISTS pg_stat_statements;` once to query it.

## Backends exiting with code 2

PostgreSQL exits a backend with status 2 when it receives `SIGQUIT`, through the crash-exit path. The postmaster sends that to every backend when **another** process died abnormally, or on an immediate shutdown. Radius never calls `pg_terminate_backend` or `pg_cancel_backend`. So code 2 is a consequence of something else, not the cause. Most likely, a backend was OOM-killed inside the 1 GB `db` container or by the slice's `MemoryMax` (logged as `terminated by signal 9`). The other possibility is that Docker killed the database after its 10 s stop grace. To confirm:

1. Find the **first** abnormal exit before a burst of code 2 exits in the PostgreSQL log (`server process (PID …) was terminated by signal 9: Killed`). The new log prefix names its application.
2. `journalctl -k | grep -i oom`, and `memory.events.local` in the `db` container's cgroup and in the slice (`oom_kill` counters).
3. If the database is the one being killed, keep `shared_buffers` at 256 MB and look at connection count × per-connection memory. Stack-wide pressure from browsers and discovery spikes (both fixed above) is the likeliest trigger.

Two further candidates are now ruled out by configuration: `SIGBUS` from a full `/dev/shm` (`shm_size: 128m`, no parallel query), and memory from many idle backends. Every pool opens connections on demand, so `SELECT application_name, state, count(*) FROM pg_stat_activity GROUP BY 1, 2` shows which process holds how many.

Workers treat a lost connection or recovery mode as a transient error. They back off up to 120 s with jitter instead of retrying every poll.

## Recommended settings for a 15 GB host with an HDD

- `CAREER_DISCOVERY_WORKERS=4` to start. Raise it to 6 after a day without `oom_kill` events and without statements in the slow-query log, and to 8 only if `docker stats` shows the discovery worker below about 550 MB at peak. Crawling is network- and pacing-bound. Each extra thread adds a few tens of MB of Python heap and some write I/O per finished company, but no browser memory.
- `MALLOC_ARENA_MAX=2` (the Compose default). Threaded crawls otherwise get up to 8 malloc arenas per core, and freed page bodies stay resident in them.
- `BROWSER_RENDER_SLOTS=1`. Renders queue behind one Chromium (about 250–270 MB PSS while open, nothing when idle). Use 2 only if renders visibly back up.
- Keep `mem_limit: 768m` per worker and 1 GB for `db`. The limits are ceilings, and the slice's 5 GB is what has to hold. Expected steady state:

| service | expected RSS |
| --- | --- |
| db | ≤ 1 GB (256 MB shared buffers + backends) |
| discovery-worker (4–8 threads, 1 browser) | ~450–600 MB peak, ~150 MB without a browser |
| worker (feeds) | ~150–250 MB |
| app (API) | ~200–300 MB, more during an apply session (Chromium) |
| other workers (search snapshot, profile match, job analysis, semantic search, application preparation) | ~100–300 MB each; the semantic worker's local embedding model is the largest |

That totals about 2.5–3.5 GB, which leaves headroom under `MemoryHigh=4G`. The `local-models` profile (llama.cpp, 4.6 GB + 1.5 GB) does not fit in this slice; run it elsewhere or not at all on this host. Check the real numbers with `docker stats --no-stream` after a day and adjust.

## Repeated writes

On a slow disk, rewriting unchanged rows is often more expensive than crawling: every avoidable `UPDATE` writes WAL, updates every index on the table, and leaves dead tuples for autovacuum. Migration `0050_skip_repeated_writes` and the worker changes alongside it eliminate the main no-op write loops without changing user-visible behavior:

- **Unchanged feed/discovery/regional jobs:** each ingested posting stores a SHA-256 `jobs.source_content_hash` of its normalized source fields, locations and enrichment version (backfilled lazily on the next scan). When an active job (`missing_complete_scans == 0`) matches its stored hash, ingestion skips row locks, attribute updates, enrichment refresh and location replacement. `last_seen_at` is refreshed only once it is older than `JOB_LAST_SEEN_REFRESH_HOURS` (default `24`). Already-closed postings are no longer rewritten on subsequent complete scans.
- **Heap fillfactor and dead title index:** `jobs` uses `fillfactor = 85` on new pages so occasional `last_seen_at` and status updates can land as HOT updates, and the unused btree `ix_jobs_title` is dropped (`ix_jobs_title_trgm` serves `ILIKE`).
- **Search snapshots:** browse snapshots are profileless, so `source_changes.analysis_changed()` and `profile_changed()` no longer bump `job_search_state`; profile search-area changes queue their own prewarm directly. The 60 s prewarm pass writes nothing when every snapshot is current. Active postings show the later of their stored `last_seen_at` and the feed's last successful scan.
- **Semantic triggers and re-embedding:** update triggers compare embedded fields with `IS DISTINCT FROM` and only then drop the stale vector and queue a refresh, so an edited record never ranks by its old text. The semantic worker skips encoding, upserts and analysis queue similarity resets when `content_hash` and `model_revision` are unchanged.
- **Analysis pre-rank and rematch fan-out:** `current_profile_set_hash` hashes only pre-rank inputs (embeddings, title roles, gate inputs, rule-out constants) instead of `user_profiles.source_version`. Non-text job edits preserve cached queue similarity. `feeds_changed` and `companies_changed` queue rematches only for active jobs and only when match-relevant fields changed (`company_id` on feeds; `state`, `country_code`, `category`, `source` on companies). `crawl_ranking.refresh_company_rank` reads a four-column projection and skips updating `companies` when nothing changed.
- **Match index rebuilds and writes:** `refresh_profile_match_indexes_once` pages only active jobs via `ix_jobs_active_id`. `profile_job_matches.match_input_hash` (covering the job, its analysis, the evidence output digest, the profile index version and the score version) lets `_refresh_application_matches_for_jobs` skip computation and match writes for unchanged pairs while still rechecking automatic Journey New entries, replacing the blanket delete with targeted deletes of no-longer-eligible rows and upserts of changed rows only.

## Background cleanup

The profile match worker removes stale data in short PostgreSQL transactions.
It checks every `CLEANUP_INTERVAL_SECONDS` (900 seconds by default) and checks
again in `CLEANUP_BUSY_SECONDS` (30 seconds) after deleting a full batch. The
defaults are 200 closed jobs, 20 snapshots and 500 rows per other category.
On a busy disk, lower the batch sizes or increase the busy interval. The
worker logs per-category deletion counts and skips rows in use by another
transaction. Apply migration `0051_cleanup_indexes` before running the new
worker. See the [retention rules](architecture.md#cleanup).

## Keeping it fixed

`tests/perf_baselines.json` holds the memory peaks, claim buffer counts and Chromium figures from these fixes. CI fails when any of them moves more than ±15 % (see [Performance and memory baselines](ci.md#performance-and-memory-baselines)). Run `scripts/ci/perf.py` to compare a change against them.
