# Container CI and releases

Run the same checks locally and in GitHub Actions:

```bash
./scripts/ci/run.sh
```

Use a running Docker Engine with Buildx and Docker Compose 2.20+, Bash, and standard shell utilities. No host Python, Node.js, database, or `.env` is required. Initial builds download base images and locked dependencies; application checks use the committed fixtures rather than live hiring-site crawls.

### Checks without Docker

On a host with Python 3.11+, Node 24, npm, ShellCheck, [mise](https://mise.jdx.dev/) and PostgreSQL 17 server binaries with PostGIS and pgvector, install the locked dependencies and run the same quality checks locally. Every database test uses PostgreSQL, so the checks run inside a throwaway cluster:

```bash
mise install
mise exec -- uv sync --locked
npm --prefix frontend ci
npm --prefix extensions/application-companion ci
mise exec actionlint@1.7.12 shellcheck@0.11.0 -- scripts/dev/postgres-sandbox.sh bash scripts/ci/check.sh
```

To run tests against an existing disposable database instead, set `TEST_POSTGRES_URL` and `DATABASE_URL` to the same URL (its name must start with `hiring_test` or `radius_test`). `tests/pg.py` migrates that database and empties every table before each test; never point it at a database you want to keep.

Install ShellCheck using your OS package manager. To run the browser shards too, install full Chromium with its OS dependencies and the pinned Codex runtime as in the workflow, then use the shard commands below. On Ubuntu, `mise exec -- uv run python -m playwright install --with-deps chromium` installs Chromium and its OS dependencies. Set `RADIUS_BROWSER_TRACE_DIR=.ci-results/browser-traces` to save a Playwright trace for each failing browser test; view one with `mise exec -- uv run python -m playwright show-trace PATH`. Traces can contain page contents and should only be shared where those contents are appropriate.

These host checks do not replace the image builds or PostgreSQL/PostGIS smoke test, which require Docker. CI runs both paths.

The container checks also exercise the bundled Codex binary against a fresh
disposable state directory with networking disabled. Native `login status`
creates helper symlinks without a login or model turn, then repeated startup
ownership repair and another status read must succeed.

### Local PostgreSQL checks

Before pushing, a local PostgreSQL server can run the real concurrency regressions and migration graph without Docker. Install PostgreSQL client tools, PostGIS and pgvector on the server; the container pins pgvector `v0.8.7` in `docker/Dockerfile.postgres`. Migrations require a cluster role named `hiring_app` for grants; if absent on a dedicated local test server, an administrator can create it with `CREATE ROLE hiring_app NOLOGIN;`. The connecting role must be able to create and drop databases and install those extensions (normally a local superuser). Configure libpq's `PGHOST`, `PGPORT`, and `PGUSER` for a **local test server**, and use a `.pgpass` file if authentication needs a password. Then run:

```bash
HIRING_LOCAL_POSTGRES=1 mise exec -- bash scripts/ci/postgres-local.sh
```

The script creates a fresh randomly named `hiring_test_ci_*` database from `template0`, runs the whole test suite, applies all migrations and checks the current heads, and drops the database on exit. If cleanup fails, the script prints its database name for manual removal. These checks do not exercise the container's separate application role, the collation-repair smoke scenario, or the production image; use `./scripts/ci/run.sh` when Docker is available. A different local PostgreSQL major version also cannot establish compatibility with the container's PostgreSQL 17.

The PostgreSQL suites include `tests/test_postgres_idle_cost.py`, which seeds 3,000 and then 40,000 jobs and measures the buffers each background worker's idle cycle touches. It fails when that cost grows with the inventory, which is what caused the production statement timeouts. Set `RADIUS_IDLE_COST_REPORT=1` to print the per-worker numbers.

### Performance and memory baselines

[`tests/perf_baselines.json`](../tests/perf_baselines.json) holds committed values for the discovery worker's performance and memory checks. A measurement may not move more than **±15 %** from its baseline in either direction. A regression fails. So does an unexplained improvement, because the baseline would then no longer describe the code. The checks count work rather than time, since wall-clock time varies by far more than 15 % between machines:

| Group | Test | Metrics |
| --- | --- | --- |
| `memory` | `tests/test_discovery_memory.py` | `tracemalloc` peak of reading broken markup (a PDF-shaped 1.5 MB page), a 300-card listing, a page with 300 000 elements, and one company's whole crawl. The values were identical on CPython 3.13 and 3.14. |
| `postgres` | `tests/test_postgres_discovery_claim_cost.py` | Buffers touched by the due window, the national-campaign window and a full claim batch at 3 000 and 40 000 companies. The data, statistics, vacuum and planner settings are fixed, so the counts repeat exactly. |
| `browser` | `tests/test_browser.py` (`RealChromiumLifecycleTests`) | Browser launches over six batches, the idle Chromium process count, and peak Chromium PSS. |

The quality job runs the memory and PostgreSQL groups as part of the suite and prints every metric against its baseline. Browser shard 1 runs the browser group with full Chromium and fails if Chromium cannot start. Locally:

```bash
mise exec -- scripts/dev/postgres-sandbox.sh uv run python scripts/ci/perf.py            # all groups, exit 1 on drift
uv run python scripts/ci/perf.py --only memory                                        # memory | postgres | browser
mise exec -- scripts/dev/postgres-sandbox.sh uv run python scripts/ci/perf.py --update   # rewrite the baselines
```

When a change moves a metric on purpose, run `--update` and commit `tests/perf_baselines.json` with the reason in the commit message. A new metric fails until it has a baseline. The browser values come from the Playwright Chromium build pinned in `uv.lock`; a Playwright update can move them and needs a deliberate `--update` from the browser job's environment.

Without a configured server, `scripts/dev/postgres-sandbox.sh` creates a throwaway cluster in a private temporary directory, listening only on `127.0.0.1` with a random password, runs the same checks, and deletes the cluster on exit. It needs PostgreSQL server binaries with PostGIS and pgvector, but no root, Docker or `.env`. Set `PG_BINDIR` if `initdb` is not under `/usr/lib/postgresql/*/bin`. Pass a command to run something else with the `PG*` variables set, for example `mise exec -- scripts/dev/postgres-sandbox.sh bash`.

On Debian, if pgvector is unavailable as a package, install the matching `postgresql-server-dev-<major>` and build the pinned pgvector release following the commands in `docker/Dockerfile.postgres`. Confirm availability with `psql -d postgres -c "SELECT name, default_version FROM pg_available_extensions WHERE name IN ('postgis', 'vector');"`. The `PGUSER` must authenticate as a PostgreSQL role; having a running server alone does not grant access.

### Agent verification cadence

During development, run focused tests and inexpensive checks for the changed code. Immediately before a requested push, run the Docker-free quality checks above, `npm --prefix frontend run build`, both browser shards below, and the local PostgreSQL checks. Also run `./scripts/ci/run.sh` when Docker is available. Report any unavailable prerequisites or checks instead of treating a partial run as the full pipeline. No push is needed to run focused tests.

Stack startup has a five-minute health-check timeout. For slower Docker hosts, including software-emulated virtual machines, give PostgreSQL startup and migrations more time:

```bash
HIRING_CI_WAIT_TIMEOUT=1200 ./scripts/ci/run.sh
```

The value must be a positive whole number of seconds. It changes the stack startup budget; the GitHub job retains its 30-minute limit.

## What the checks cover

The script builds a quality image with Python and Node, then runs actionlint for the workflows, ShellCheck for the CI scripts, changelog validation, Python unittest suites, extension formatting, and frontend/extension Node regression checks inside containers. The quality container runs the whole Python suite against a disposable `hiring_test` database on the freshly built PostgreSQL/PostGIS/pgvector image, over an internal network without internet access; browser suites are skipped unless explicitly enabled. The combined app image runs the TypeScript/Vite production build, then an isolated PostgreSQL/PostGIS Compose stack exercises migrations, repeatable fixture imports, API requests, and the built frontend. The CI override disables background crawlers during the smoke run.

The PostgreSQL image build requires glibc to keep the persistent cluster's libc family stable. The smoke test forces stale collation metadata, replays the repair migration, and verifies that the version stays stale while reindexing is blocked, then refreshes after a populated text index is rebuilt. It also checks the usable company index and compares applied revisions against Alembic's migration graph before and after repair. Adding a migration does not require updating a hard-coded expected head. Static assertions about the exact image tag and historical migration SQL were removed in favor of checking the built image and real migration behavior.

Each invocation uses a unique Compose project and disposable database volume. Cleanup removes that run's containers, network, and volumes on success or failure; the deployment's `hiring_db` volume is separate. Build caches and local images remain available for subsequent runs. Logs are written to `.ci-results/`, which is ignored by Git. The container job uploads `.log` and `.txt` files; browser jobs upload traces of failed tests. Artifacts are retained for seven days. Dotenv files, database contents, and private source captures are not included in artifacts. Docker build contexts exclude local `.env` files, private `data/`, and CV source files; the committed sanitized fixtures remain available to tests and seeds.

To investigate a failure, read the failing command in the terminal or workflow log and inspect the corresponding `.ci-results/` log. Fix the underlying failure and rerun the complete command. The isolated database is intentionally removed after the run.

Health logs preserve probe timestamps, exit codes and output before teardown.

## GitHub workflow

[Container CI](../.github/workflows/container-images.yml) runs on pull requests, pushes to `main`, pushes of `v*` tags, and manual dispatch. It has no path filters, so documentation-only pull requests also produce the required check. Require both stable **Container checks** and **Radius extension** statuses in a ruleset or branch protection rule for `main`; optionally require review and an up-to-date branch. Repository administrators configure those GitHub settings separately from the workflow.

Pull requests and manual dispatch run checks without registry login or publication. The workflow's default token permission is `contents: read`, and checkout does not persist credentials. Publication uses a separate job with `packages: write`, which only runs after checks pass on a push to `main` or a valid stable release tag. Tag checks require the tagged commit to be reachable from `origin/main` and reject malformed tags, versions that differ from `pyproject.toml`, and missing or empty dated changelog entries before publishing images. There is no `pull_request_target` trigger. New commits cancel older checks for the same pull request; publication jobs are not canceled by concurrency settings. Check and image jobs have a 30-minute timeout. A separate five-minute job requests `contents: write` to create the GitHub Release only after both images publish successfully.

### Keeping the pipeline fast

The successful PR run [40300241093](https://github.com/lr101/hiring-scraper/actions/runs/40300241093) took about ten minutes: 515 seconds for 133 extension tests, compared with 92 seconds for 857 backend tests. The pipeline therefore retains the backend regressions and all browser behavior scenarios, and reduces repeated work:

- Two browser jobs each run half the discovered tests, in deterministic test-ID order. New browser tests are included automatically. The stable **Radius extension** check requires both shards to succeed; one failure does not cancel the other shard's diagnostics.
- Node checks and extension formatting run once in the quality image. The packaging regression runs once in the backend suite. The frontend is built in the app image and in each browser job that consumes it, without an additional unused quality-image build.
- Buildx Bake builds all three CI images with independent GitHub Actions layer caches. App and database cache scopes are shared with publication. The pinned semantic-model download precedes application source copies, so backend edits can reuse that layer. Cache misses still build and test the full images; no registry write credentials are needed on PRs.
- Ordinary checks use a shallow checkout; tag validation keeps full history for its ancestry check.

The workflow builds fixed local image tags through `compose.ci.yaml` and `docker-bake.ci.hcl`, then runs `HIRING_CI_PREBUILT=1 ./scripts/ci/run.sh`. This mode requires all three images to exist and retags them into the invocation's private Compose project. Normal local invocations still build images automatically. Cold runs populate the caches; warm-run timing depends on which dependency layers changed. Cache exports have a two-minute budget and export failures do not fail otherwise valid image builds.

To reproduce the browser jobs after installing the locked Python/frontend dependencies, and full Playwright Chromium with its OS dependencies, install the pinned Codex runtime and run both shards in the same shell:

```bash
npm --prefix runtime/codex ci --ignore-scripts
RADIUS_CI_CODEX_RUNTIME="$(mktemp -d)"
RADIUS_CI_CODEX_STATE="$(mktemp -d)"
node runtime/codex/export-runtime.mjs "$RADIUS_CI_CODEX_RUNTIME"
chmod 700 "$RADIUS_CI_CODEX_STATE"
export RADIUS_CODEX_BIN="$RADIUS_CI_CODEX_RUNTIME/bin/codex"
export RADIUS_CODEX_STATE_DIR="$RADIUS_CI_CODEX_STATE"
npm --prefix frontend run build
export TEST_POSTGRES_URL=postgresql+psycopg://...@127.0.0.1:5432/radius_test DATABASE_URL="$TEST_POSTGRES_URL"
RADIUS_EXTENSION_BROWSER_TESTS=1 uv run python scripts/ci/test_shard.py --top-level-directory tests --shard 1 --shards 2
RADIUS_EXTENSION_BROWSER_TESTS=1 uv run python scripts/ci/test_shard.py --top-level-directory tests --shard 2 --shards 2
RADIUS_APPLY_BROWSER_TESTS=1 uv run python -m unittest -v tests.apply_session.test_apply_session
```

The GitHub browser jobs build that database from `docker/Dockerfile.postgres` in the checkout and run it on `127.0.0.1:5432`.

Unsharded discovery remains available with `RADIUS_EXTENSION_BROWSER_TESTS=1 uv run python -m unittest discover -s tests/application_companion -t tests -v`. Browser jobs use fresh contexts and disposable databases per test. They retain the shipped-package, real API/PDF, stale-document, navigation-race, consent, and no-automatic-submit regressions. Change-based test exclusion and broad removal of behavioral tests were avoided because they can hide cross-component regressions.

Actions are pinned to verified release commit hashes, with their versions recorded beside the pins. Build base images are pinned to the manifest digests resolved by Docker so checks and publishing use the same bases. [Dependabot](../.github/dependabot.yml) checks actions, Docker images, Compose images, `frontend/package-lock.json`, and `uv.lock` weekly. Dependency updates go through the same container checks. GitHub documents the supported [Dependabot ecosystems](https://docs.github.com/en/code-security/reference/supply-chain-security/supported-ecosystems-and-repositories).

## Published images

After successful checks, the workflow builds and publishes two `linux/amd64` image variants to the existing GHCR package:

```text
ghcr.io/lr101/hiring-scraper/hiring-scraper
ghcr.io/lr101/hiring-scraper/hiring-scraper:db-latest
```

The `latest` image contains the API, migration command, background worker commands, and the built frontend. The `db-latest` image contains PostgreSQL 17, PostGIS 3.5, and pgvector. Database tags add a `db-` prefix to the matching commit, `latest`, and release-version tags so both images can share the existing public package without tag collisions. Publishing uses the repository's `GITHUB_TOKEN`; no personal access token is needed for the workflow. Both images include OCI source and revision labels. Public image pulls need no login.

| Trigger | Published tags |
| --- | --- |
| Push to `main` | App gets full commit SHA and `latest`; database gets `db-` prefixed equivalents |
| Push tag `v1.2.3` | App gets full commit SHA, `v1.2.3`, and `1.2.3`; database gets `db-` prefixed equivalents |
| Push an invalid or prerelease `v*` tag | Validation fails; no images or GitHub Release are published |
| Pull request or manual dispatch | No publication |

Release tags never move `latest` or `db-latest`. Tag normalization follows the official [Docker metadata action](https://github.com/docker/metadata-action#image-name-and-tag-sanitization). The GitHub Release job waits for both image publications to succeed.

## Preparing a release

The release source of truth is `pyproject.toml` plus [CHANGELOG.md](../CHANGELOG.md).
The private frontend package version is independent and does not need to match.
Only stable `vMAJOR.MINOR.PATCH` tags are supported. Use Semantic Versioning:
patch for compatible fixes, minor for compatible features, and major for breaking
changes. During `0.x` development, describe breaking changes explicitly and use a
new minor version for them.

1. Open a release preparation PR from `main`. Choose the next version; `0.2.0` is
   the existing application version and can be the first release if appropriate.
2. Set `project.version` in `pyproject.toml`, then run `mise exec -- uv lock` to
   update the lockfile's project version. Do not edit dependency versions by hand.
3. Move the relevant `Unreleased` bullets into a section such as
   `## [0.2.0] - YYYY-MM-DD`, using the actual release date. Keep an empty
   `## [Unreleased]` section above it. Include migration steps and breaking changes.
4. Validate the prepared entry and run the complete checks:

   ```bash
   python3 scripts/ci/release_notes.py --tag v0.2.0
   ./scripts/ci/run.sh
   ```

5. Merge the reviewed PR, then create and push an annotated tag on that commit.
   Replace `v0.2.0` with the prepared version throughout:

   ```bash
   git switch main
   git pull --ff-only origin main
   git tag -a v0.2.0 -m "Radius v0.2.0"
   git push origin v0.2.0
   ```

The tag push runs validation and the complete container checks, publishes both
GHCR images, then creates a published GitHub Release titled `Radius v0.2.0` using
only that version's changelog body. GitHub supplies source archives; this workflow
does not publish to PyPI or npm. Release creation uses the runner's GitHub CLI with
[`--verify-tag` and `--notes-file`](https://cli.github.com/manual/gh_release_create),
so it does not create an unprepared tag or generate notes from arbitrary commits.
GitHub determines the latest stable Release automatically; this is independent
of the GHCR `latest` tag, which continues to track `main`.

## Recovering a failed release

For a transient check, registry, or GitHub API failure, rerun the failed jobs in
the original tag-triggered Actions run. Manual workflow dispatch performs checks
only and cannot publish a release. Release creation leaves an existing release
unchanged, so rerunning a successful publication does not overwrite curated notes.
If the image published but release creation failed, rerun the release job.
An existing draft causes the job to fail rather than silently reporting success;
resolve the draft in GitHub before retrying.

If validation fails because the tagged source is wrong, fix it through a new PR
and use a new version and tag. Do not move or reuse a published tag. Fix incorrect
release notes deliberately in GitHub rather than expecting a rerun to edit them.
See [the maintainer checklist](maintaining.md) for rulesets, package permissions,
and private vulnerability reporting settings.

For deployments, prefer tags from the same full commit SHA, or pin each image to its own digest:

```dotenv
HIRING_APP_IMAGE=ghcr.io/lr101/hiring-scraper/hiring-scraper:FULL_COMMIT_SHA
HIRING_DB_IMAGE=ghcr.io/lr101/hiring-scraper/hiring-scraper:db-FULL_COMMIT_SHA
```

```bash
docker compose pull app db
docker compose up -d --no-build
```

The repository is [lr101/hiring-scraper](https://github.com/lr101/hiring-scraper). Follow [GitHub Actions](https://github.com/lr101/hiring-scraper/actions/workflows/container-images.yml) for check and publication results. Repository administrators configure branch protection or rulesets; the workflow supplies the **Container checks** status.
