"""Committed performance and memory baselines.

A measurement may not move more than ``TOLERANCE`` (15 %) from its committed
value in either direction. A regression fails, and so does an unexplained
improvement: then the baseline no longer describes the code and must be
updated deliberately, with the reason in the commit.

The metrics count work rather than wall-clock time, which varies far more than
15 % between machines: PostgreSQL buffers touched, ``tracemalloc`` peak bytes,
Chromium processes. They were identical on CPython 3.13 (browser jobs) and
3.14 (quality image), so one value serves both. Run ``scripts/ci/perf.py`` to see every metric against its
baseline, and ``scripts/ci/perf.py --update`` to rewrite the baselines.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

BASELINES = Path(__file__).with_name("perf_baselines.json")
TOLERANCE = 0.15
UPDATE_ENV = "RADIUS_PERF_UPDATE"
REPORT_ENV = "RADIUS_PERF_REPORT"


def _load() -> dict:
    try:
        return json.loads(BASELINES.read_text())
    except FileNotFoundError:
        return {"tolerance": TOLERANCE, "metrics": {}}


def check(name: str, value: float, unit: str) -> str | None:
    """Record ``value`` and return a failure message when it is outside the tolerance."""
    value = round(float(value), 1)
    data = _load()
    baseline = data["metrics"].get(name, {}).get("value")
    if report := os.getenv(REPORT_ENV):
        with open(report, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"name": name, "value": value, "unit": unit, "baseline": baseline}) + "\n")
    if os.getenv(UPDATE_ENV) == "1":
        data["tolerance"] = TOLERANCE
        data["metrics"][name] = {"value": value, "unit": unit}
        data["metrics"] = dict(sorted(data["metrics"].items()))
        BASELINES.write_text(json.dumps(data, indent=2) + "\n")
        return None
    if baseline is None:
        return f"{name}: no committed baseline (measured {value:g} {unit}); run scripts/ci/perf.py --update"
    if abs(value - baseline) > TOLERANCE * abs(baseline):
        change = (value - baseline) / baseline if baseline else float("inf")
        return (f"{name}: {value:g} {unit}, baseline {baseline:g} ({change:+.0%}; allowed ±{TOLERANCE:.0%}). "
                "If the change is intended, run scripts/ci/perf.py --update and commit the new baseline.")
    return None


def assert_within_baselines(testcase, measurements: dict[str, tuple[float, str]]) -> None:
    """Check every ``name: (value, unit)`` and fail once with all drifted metrics."""
    failures = [failure for name, (value, unit) in measurements.items() if (failure := check(name, value, unit))]
    testcase.assertEqual(failures, [], "\n".join(failures))
