# Troubleshoot a slow Radius host

If discovery slows down, check PostgreSQL logs for slow queries, temporary files and lock waits. Check the kernel and container memory counters before raising worker limits. A previous incident combined leaked Chromium processes, binary downloads parsed as HTML and queue claims that sorted the full inventory.

New settings apply on the next `docker compose up -d db`. The `pg_stat_statements` library needs that restart; run `CREATE EXTENSION IF NOT EXISTS pg_stat_statements;` once to query it.

## Backends exiting with code 2

PostgreSQL exits a backend with status 2 when it receives `SIGQUIT`, through the crash-exit path. The postmaster sends that to every backend when **another** process died abnormally, or on an immediate shutdown. Radius never calls `pg_terminate_backend` or `pg_cancel_backend`. So code 2 is a consequence of something else, not the cause. Most likely, a backend was OOM-killed inside the 1 GB `db` container or by the slice's `MemoryMax` (logged as `terminated by signal 9`). The other possibility is that Docker killed the database after its 10 s stop grace. To confirm:

1. Find the **first** abnormal exit before a burst of code 2 exits in the PostgreSQL log (`server process (PID …) was terminated by signal 9: Killed`). The new log prefix names its application.
2. `journalctl -k | grep -i oom`, and `memory.events.local` in the `db` container's cgroup and in the slice (`oom_kill` counters).
3. If the database is the one being killed, keep `shared_buffers` at 256 MB and look at connection count × per-connection memory. Stack-wide pressure from browsers and discovery spikes (both fixed above) is the likeliest trigger.

## Recommended settings for a 15 GB host with an HDD

- `CAREER_DISCOVERY_WORKERS=4` to start. Raise it to 6 after a day without `oom_kill` events and without statements in the slow-query log, and to 8 only if `docker stats` shows the discovery worker below about 550 MB at peak. Crawling is network- and pacing-bound. Each extra thread adds a few tens of MB of Python heap and some write I/O per finished company, but no browser memory.
- `MALLOC_ARENA_MAX=2` (the Compose default). Threaded crawls otherwise get up to 8 malloc arenas per core, and freed page bodies stay resident in them.
- `BROWSER_RENDER_SLOTS=1`. Renders queue behind one Chromium (about 250–270 MB PSS while open, nothing when idle). Use 2 only if renders visibly back up.

## Background cleanup

The profile match worker removes stale data in short PostgreSQL transactions.
It checks every `CLEANUP_INTERVAL_SECONDS` (900 seconds by default) and checks
again in `CLEANUP_BUSY_SECONDS` (30 seconds) after deleting a full batch. The
defaults are 200 closed jobs, 20 snapshots, 20,000 snapshot results (in
5,000-row transactions), and 500 rows per other category.
On a busy disk, lower the batch sizes or increase the busy interval. The
worker logs per-category deletion counts and skips rows in use by another transaction. See [retention rules](architecture.md#cleanup).

## Keeping it fixed

`tests/perf_baselines.json` holds the memory peaks, claim buffer counts and Chromium figures from these fixes. CI fails when any of them moves more than ±15 % (see [Performance and memory baselines](ci.md#performance-and-memory-baselines)). Run `scripts/ci/perf.py` to compare a change against them.
