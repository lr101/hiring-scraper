"""Check the performance and memory baselines (tests/perf_baselines.json, ±15 %).

    python scripts/ci/perf.py                     # every group, a table, exit 1 on drift
    python scripts/ci/perf.py --only memory       # memory | postgres | browser
    python scripts/ci/perf.py --update            # measure and rewrite the baselines
    python scripts/ci/perf.py --summary FILE      # table for measurements a test run wrote

The postgres group needs a disposable TEST_POSTGRES_URL (wrap the command in
scripts/dev/postgres-sandbox.sh); the browser group needs Playwright's
Chromium. A group whose prerequisites are missing is reported as not measured.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
GROUPS = {
    "memory": ["tests.test_discovery_memory"],
    "postgres": ["tests.test_postgres_discovery_claim_cost"],
    "browser": ["tests.test_browser.RealChromiumLifecycleTests"],
}


def _baselines() -> tuple[float, dict]:
    data = json.loads((ROOT / "tests" / "perf_baselines.json").read_text())
    return float(data["tolerance"]), data["metrics"]


def _measurements(report: Path) -> dict[str, dict]:
    found: dict[str, dict] = {}
    if report.exists():
        for line in report.read_text().splitlines():
            if line.strip():
                entry = json.loads(line)
                found[entry["name"]] = entry
    return found


def summarize(report: Path, groups: list[str] | None = None) -> int:
    """Print every metric against its baseline; the number of drifted metrics."""
    tolerance, baselines = _baselines()
    measured = _measurements(report)
    prefixes = {"memory": "memory.", "postgres": "postgres.", "browser": "browser."}
    names = sorted(set(baselines) | set(measured))
    if groups:
        names = [name for name in names if any(name.startswith(prefixes[group]) for group in groups)]
    rows, drifted = [], 0
    for name in names:
        baseline = baselines.get(name, {}).get("value")
        entry = measured.get(name)
        unit = (entry or baselines.get(name, {})).get("unit", "")
        if entry is None:
            rows.append((name, _number(baseline), "-", "-", "not measured"))
            continue
        value = entry["value"]
        if baseline is None:
            rows.append((name, "-", _number(value), "-", "no baseline"))
            drifted += 1
            continue
        change = (value - baseline) / baseline if baseline else 0.0
        ok = abs(value - baseline) <= tolerance * abs(baseline)
        drifted += not ok
        rows.append((name, _number(baseline), _number(value), f"{change:+.1%}", "ok" if ok else "DRIFT"))
    header = ("metric", "baseline", "measured", "change", f"status (±{tolerance:.0%})")
    widths = [max(len(str(row[index])) for row in [header, *rows]) for index in range(len(header))]
    for row in [header, *rows]:
        print("  ".join(str(cell).ljust(width) for cell, width in zip(row, widths)).rstrip())
    if drifted:
        print(f"\n{drifted} metric(s) outside ±{tolerance:.0%}. If the change is intended, run "
              "scripts/ci/perf.py --update and commit tests/perf_baselines.json with the reason.")
    return drifted


def _number(value) -> str:
    if value is None:
        return "-"
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.1f}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", nargs="+", choices=sorted(GROUPS), help="groups to measure (default: all)")
    parser.add_argument("--update", action="store_true", help="rewrite the baselines from this run")
    parser.add_argument("--summary", type=Path, help="only summarize a report file a test run wrote")
    args = parser.parse_args()
    if args.summary:
        summarize(args.summary, args.only)
        return 0  # the test run that wrote the report already failed on drift
    groups = args.only or list(GROUPS)
    with tempfile.TemporaryDirectory() as folder:
        report = Path(folder) / "perf.jsonl"
        environment = {**os.environ, "RADIUS_PERF_REPORT": str(report)}
        if args.update:
            environment["RADIUS_PERF_UPDATE"] = "1"
        modules = [module for group in groups for module in GROUPS[group]]
        tests = subprocess.run([sys.executable, "-m", "unittest", *modules], cwd=ROOT, env=environment)
        print()
        drifted = summarize(report, groups)
    if args.update:
        print("\nBaselines updated in tests/perf_baselines.json." if tests.returncode == 0 else
              "\nSome checks failed; review the output before committing updated baselines.")
        return tests.returncode
    return 1 if tests.returncode or drifted else 0


if __name__ == "__main__":
    sys.exit(main())
