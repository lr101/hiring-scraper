"""The ±15 % rule for committed performance and memory baselines."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import perf_baseline


class PerfBaselineTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / "baselines.json"
        self.path.write_text(json.dumps({"tolerance": 0.15, "metrics": {"m": {"value": 100.0, "unit": "KiB"}}}))
        self.stack = [patch.object(perf_baseline, "BASELINES", self.path),
                      patch.dict("os.environ", {}, clear=False)]
        for item in self.stack:
            item.start()
        import os
        os.environ.pop(perf_baseline.UPDATE_ENV, None)
        os.environ.pop(perf_baseline.REPORT_ENV, None)

    def tearDown(self):
        for item in reversed(self.stack):
            item.stop()
        self.folder.cleanup()

    def test_both_directions_beyond_fifteen_percent_fail(self):
        self.assertIsNone(perf_baseline.check("m", 115, "KiB"))
        self.assertIsNone(perf_baseline.check("m", 85, "KiB"))
        self.assertIn("+16%", perf_baseline.check("m", 116, "KiB"))
        self.assertIn("-16%", perf_baseline.check("m", 84, "KiB"), "an unexplained improvement also fails")

    def test_a_metric_without_a_baseline_fails_until_recorded(self):
        self.assertIn("no committed baseline", perf_baseline.check("new", 5, "KiB"))

    def test_update_mode_records_instead_of_failing(self):
        import os
        os.environ[perf_baseline.UPDATE_ENV] = "1"
        self.assertIsNone(perf_baseline.check("m", 300, "KiB"))
        self.assertIsNone(perf_baseline.check("new", 5, "KiB"))
        metrics = json.loads(self.path.read_text())["metrics"]
        self.assertEqual((metrics["m"]["value"], metrics["new"]["value"]), (300, 5))


if __name__ == "__main__":
    unittest.main()
