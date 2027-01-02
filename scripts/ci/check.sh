#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."

printf '%s\n' 'Checking workflow and shell syntax'
actionlint .github/workflows/*.yml
shellcheck scripts/ci/*.sh
python scripts/ci/release_notes.py

printf '%s\n' 'Compiling Python source and running regression tests'
python -m compileall -q hiring_scraper scripts/ci
python scripts/ci/test_database.py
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
node tests/frontend_journey.mjs
node tests/frontend_applications.mjs
node tests/frontend_application_interactions.mjs
node tests/frontend_sheet_import.mjs
node tests/frontend_application_documents.mjs
node tests/frontend_documents_editing.mjs
node tests/frontend_documents_copy_text.mjs
node tests/frontend_documents_selection.mjs
node tests/frontend_documents_types.mjs
node tests/frontend_navigation.mjs
node --test tests/test_extension_autofill.mjs
