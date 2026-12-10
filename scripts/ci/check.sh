#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

printf '%s\n' 'Checking workflow and shell syntax'
actionlint .github/workflows/*.yml
shellcheck scripts/ci/*.sh
python scripts/ci/release_notes.py

printf '%s\n' 'Compiling Python source and running regression tests'
python -m compileall -q hiring_scraper scripts/ci
# Every database test runs on PostgreSQL (tests/pg.py migrates and empties it).
python scripts/ci/test_database.py
# The suite holds memory and claim-cost measurements to tests/perf_baselines.json
# (±15 %); print every metric against its baseline whether or not tests passed.
perf_report=$(mktemp)
tests_status=0
RADIUS_PERF_REPORT="$perf_report" python -m unittest discover -s tests -v || tests_status=$?
printf '%s\n' 'Performance and memory baselines'
python scripts/ci/perf.py --summary "$perf_report" --only memory postgres
rm -f "$perf_report"
if [ "$tests_status" -ne 0 ]; then
    exit "$tests_status"
fi

printf '%s\n' 'Checking profile behavior with Node and the real Python matcher'
node frontend/test-match-display.mjs
node tests/frontend_profile_defaults.mjs
node tests/frontend_profile_languages.mjs
node tests/frontend_profile_onboarding.mjs
node tests/frontend_applications.mjs
node tests/frontend_application_interactions.mjs
node tests/frontend_application_form.mjs
node tests/frontend_application_documents.mjs
node tests/frontend_documents_editing.mjs
node tests/frontend_documents_types.mjs
node tests/frontend_todays_focus.mjs
node tests/frontend_auto_apply_inbox.mjs
npm --prefix extensions/application-companion run check
npm --prefix extensions/application-companion test
# The app image already runs the TypeScript/Vite build and its output is served
# by the PostgreSQL smoke stack. Browser shards build their own tested bundle.
