# Radius

Radius finds public jobs in Germany, ranks them against your profile and tracks applications in Journey. You can prepare documents and fill forms for review. [Auto-apply](docs/auto-apply.md) is optional and starts in dry run.

## Local development

Requires Python 3.11+, Node.js 22.13+, [mise](https://mise.jdx.dev/), and either
Docker or a local PostgreSQL 17 with PostGIS and pgvector.

Start the database (the project's image, published on `127.0.0.1:5432`):

```bash
cp .env.example .env   # set POSTGRES_PASSWORD; see Compose deployment
docker compose -f compose.yaml -f compose.dev.yaml up -d db
export DATABASE_URL="postgresql+psycopg://postgres:<POSTGRES_PASSWORD>@127.0.0.1:5432/hiring"
```

Then migrate, seed the Karlsruhe fixture and start the API:

```bash
mise install
mise exec -- uv sync --locked
mise exec -- uv run python scripts/dev/migrate.py
mise exec -- uv run hiring-seed
mise exec -- uv run uvicorn hiring_scraper.app.api:app --reload
```

`scripts/dev/migrate.py` runs the Alembic migrations plus the rollback-safe step the
container entrypoint applies, so the local schema matches a deployment.

Background work runs in workers, as in production. Start each in its own terminal
(all use the same `DATABASE_URL`):

```bash
mise exec -- uv run python -m hiring_scraper.app.discovery_worker
mise exec -- uv run python -m hiring_scraper.app.semantic_search_worker
mise exec -- uv run python -m hiring_scraper.app.job_analysis_worker
mise exec -- uv run python -m hiring_scraper.app.worker                  # feed scans
mise exec -- uv run python -m hiring_scraper.app.search_snapshot_worker  # browse results
mise exec -- uv run python -m hiring_scraper.app.profile_match_worker    # Journey matching
mise exec -- uv run python -m hiring_scraper.app.application_preparation_worker
mise exec -- uv run python -m hiring_scraper.app.auto_apply_worker       # opt-in auto-apply, sheet import & IMAP inbox
```

In another terminal, start the frontend:

```bash
cd frontend
npm ci
npm run dev
```

Open <http://localhost:5173>.

## Set up your search

Add a location in **Search areas**. Company results use establishment locations. Job results use workplaces and remote eligibility. If a posting has no workplace, Radius can use the employer's location and labels it unknown.

Save your profile and attach a marked English or German LaTeX CV. Keep employers, dates and entry IDs consistent across translations. Contact details and work permissions are shared. Review each language's wording separately.

Choose [GPT-6 Luna or local models](docs/local-models.md) in Settings. Luna uses your connected ChatGPT account. Local matching requires the optional model servers. While analysis runs, browse jobs by text and open a posting to see its evidence.

Track applications in Journey, a list that reads like an inbox. Each row shows the match score, stage, document status, auto-apply state, matched employer emails and when you last applied to the same employer. Select a row to preview the job beside the list, or switch to expanding rows in place. Stages are grouped into To review, To apply, Applied, Interview, Offer and Archive. The Needs you tab collects jobs auto-apply is waiting on you for. Hovering a tab says what it holds, and “How stages work” lists the only cases where Radius moves a job by itself: a new match, an auto-apply send, a recognised interview or rejection email, a taken-down posting, and a sheet import. Each job also says who put it in its current stage. Journey keeps recent responses in the browser and refreshes them in the background, so switching between the list and a job does not wait for the server. It also returns you to the same tab, page, row and scroll position. Rows that changed since you last opened them, such as a new email, finished documents, a stage change or a closed posting, are marked like unread mail. The documents section has copy buttons for the contact address, email subject, email text and letter text. Explore uses the same list for jobs in your search area that are not in your Journey yet, best match first. “+ To apply” adds one to Journey, a swipe left dismisses it, and “Hide Journey jobs” shows them again. [Prepare documents and fill forms](docs/application-preparation.md) for manual submission. The auto-apply queue and settings open from the Journey toolbar.

### City election context

German city and municipality records show the AfD share of valid second votes in
the 2025 Bundestag election. This is an aggregate result from the latest federal
election, not a live poll or a measure of any individual resident. The source is
the Federal Returning Officer's [2025 polling-district CSV release](https://www.bundeswahlleiterin.de/mitteilungen/bundestagswahlen/2025/20250430_wbz_btw25.html).
The checked-in municipality file is derived from its published CSV using
[`scripts/import_btw2025_municipality_results.py`](scripts/import_btw2025_municipality_results.py).

Profile settings can optionally add or deduct up to 20 raw points before v2
calibration based on this share. A value of 0 disables the adjustment; a positive setting raises
scores below 25% and lowers scores above 25%, capped at the selected value. Only
unambiguous municipality-name matches are used, so missing or ambiguous city
data leaves the match unchanged. Job details show the leading party's vote share
and city in a dedicated overview row.
Some postal ballots were counted for a
shared local authority and cannot be assigned to one municipality; those
polling-place-only figures are labelled and never affect scores. Fully remote
jobs are not adjusted by a city result.

## Compose deployment

Use the published app and PostgreSQL images from the same commit. Compose runs migrations before starting the API and workers. A fresh deployment starts without demo data.

Copy `compose.yaml`, `docker/chromium.apparmor`, `.env.example`, and `docker/chromium-seccomp.json` to the deployment host, preserving the `docker/` path. On Ubuntu 24.04+, install the included AppArmor profile so the host can selectively allow Chromium's sandbox user namespace:

```bash
sudo install -m 0644 docker/chromium.apparmor /etc/apparmor.d/hiring-scraper-chromium
sudo apparmor_parser -r /etc/apparmor.d/hiring-scraper-chromium
```

For a new deployment, create the configuration once. Keep the existing file when upgrading.

```bash
cp .env.example .env
chmod 600 .env
```

On hosts using the profile, set `HIRING_APPARMOR_PROFILE=hiring-scraper-chromium` in `.env`. Replace each placeholder password with a separate value generated by `openssl rand -hex 32`.

> **Security note (`APP_BIND`):** Radius has no built-in login, and Auto-apply exposes mailbox content and send controls. Compose keeps `APP_BIND=0.0.0.0` by default for deployments behind an authenticating proxy (such as an OIDC forward-auth proxy); set `APP_BIND=127.0.0.1` in `.env` unless the API sits behind an authenticating proxy.

```bash
docker compose pull
docker compose up -d --no-build
```

If startup is already failing with `extension "vector" is not available`, pull the published database image and recreate the database and app containers:

```bash
docker compose pull db
docker compose up -d --no-build --force-recreate
```

This keeps the named database volume. Once PostgreSQL is healthy, the migration service runs against the updated image.

Open <http://localhost:8080> (or the `APP_PORT` you set in `.env`). `docker compose down` preserves the database volume; use `docker compose down --volumes` to erase it. For a pinned deployment, set `HIRING_APP_IMAGE` and `HIRING_DB_IMAGE` in `.env` to the tags from the same commit (`COMMIT_SHA` for the app and `db-COMMIT_SHA` for the database), or pin each image to its own digest. Then run `docker compose pull && docker compose up -d --no-build`.

Before upgrading, back up PostgreSQL and the Codex volume. Stop older workers before starting the new ones. Migration `0053` stops if multiple profiles exist. Resolve them before retrying.

## Public crawling

The Docker image includes headless Chromium. For local development, install it once with `mise exec -- uv run playwright install --only-shell chromium`. Headless rendering executes page JavaScript. Ubuntu 24.04+ deployments use the included AppArmor profile instead of changing the host-wide user-namespace policy. The custom seccomp profile is based on [Moby's default profile](https://github.com/moby/moby/blob/f40e9e46a30434c87dc3505dfcd2d605d6b55466/vendor/github.com/moby/profiles/seccomp/default.json) and adds only namespace calls gated on `CLONE_NEWUSER`; Chromium's own sandbox remains enabled. The scanner does not solve CAPTCHAs, bypass challenges, sign in, or reuse human session cookies.

Public career discovery, website verification, feed refresh, and detail enrichment
do not request or enforce robots.txt. Requests retain the identifying user agent,
public-IP checks, bounded redirects, request caps, and per-origin pacing. HTTP
429/503 pauses that origin, honoring `Retry-After`, while other origins can
continue. A bot or CAPTCHA challenge stops the affected scan and is recorded as
`bot_challenge`; the scanner does not attempt to solve it.

## Documentation

- [Architecture](docs/architecture.md)
- [Models for job matching](docs/local-models.md)
- [Auto-apply](docs/auto-apply.md) and [Application inbox](docs/auto-apply-inbox.md)
- [Saved CVs, structured application documents and PDF export](docs/application-preparation.md)
- [Running on a small host with a slow disk](docs/operations-slow-disk.md)
- [Demo application profile](fixtures/demo-application/README.md)
- [CI and release guide](docs/ci.md)
- [Changelog](CHANGELOG.md)
- [Contributing](CONTRIBUTING.md)
- [Code of Conduct](CODE_OF_CONDUCT.md)
- [Security policy](SECURITY.md)

## License

The software is licensed under the [MIT License](LICENSE). Third-party data retains
its respective licenses and attribution requirements.

The Karlsruhe seed fixture includes OpenStreetMap-derived data. See [OpenStreetMap attribution and license](https://www.openstreetmap.org/copyright); other source data retains its respective rights.
