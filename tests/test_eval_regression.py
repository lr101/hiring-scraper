"""Dataset integrity checks and regression gates for job matching."""
from __future__ import annotations

import json
import os
import unittest
from collections import Counter, defaultdict
from collections.abc import Mapping

from tests.eval import cv as private_dataset
from tests.eval import public as public_dataset
from tests.eval.cv.check import group_near_duplicate_jobs
from tests.eval.cv.check import validate_dataset as validate_private_dataset
from tests.eval.public.check import validate_dataset as validate_public_dataset
from tests.eval.metrics import max_value_share_limit, score_band
from tests.eval.run import (
    BASELINE_PATH,
    HARD_HIDE_TAGS,
    MATCHERS,
    assign_split,
    baseline_path,
    evaluate,
    evaluate_clause_removal,
    get_dataset,
    get_matcher,
    load_cases,
    load_profiles,
)

MIN_HARD_HIDE_GATE_CASES = 3
MIN_PROFILE_GATE_CASES = 15
# The public set is a compact 71-case selection (every grade per profile, every hard-hide
# category and adversarial tag, complete DE/EN pairs) so model outputs re-record in ~25 min.
# Translation-pair coverage the dataset must keep, (profile, pair) combinations that are compared.
MIN_PAIR_COUNT = {"public": 9, "private": 0}

# Dataset-specific shape expectations: (min cases, min profiles, must contain profile id)
DATASET_SHAPE = {
    "public": {"min_cases": 70, "min_profiles": 6, "min_cases_per_profile": 10, "required_profile": None},
    "private": {"min_cases": 200, "min_profiles": 5, "min_cases_per_profile": 15, "required_profile": "base"},
}


def _require_dataset(testcase: unittest.TestCase, dataset: str) -> None:
    if not DATASET_AVAILABILITY[dataset]():
        testcase.skipTest(
            f"{dataset} evaluation dataset not present on this machine "
            f"(private data lives in {private_dataset.CV_EVAL_DIR}); gates skipped"
        )


DATASET_AVAILABILITY = {
    "public": public_dataset.is_available,
    "private": private_dataset.is_available,
}

REQUIRED_PROFILE_KEYS = {
    "desired_roles",
    "secondary_roles",
    "skills",
    "languages",
    "language_levels",
    "experience_years",
    "summary",
    "application_details",
    "cv_career_facts",
    "skill_evidence",
    "application_preferences",
    "education",
}


def check_regression_gates(report: dict, baseline: dict, *, min_pairs: int = 0) -> list[str]:
    """Compare an evaluation report against a baseline and return gate failure messages.

    ``min_pairs`` makes the translation-pair gates mandatory: both the baseline and the
    report must then carry at least that many DE/EN pairs with parity metrics.
    """
    failures: list[str] = []
    b_overall = baseline["overall"]
    c_overall = report["overall"]
    if min_pairs:
        for name, overall in (("baseline", b_overall), ("report", c_overall)):
            if int(overall.get("pair_count", 0)) < min_pairs:
                failures.append(f"{name} has {overall.get('pair_count', 0)} DE/EN pairs (< {min_pairs})")
            for metric in ("de_en_parity", "pair_eligibility_disagreement"):
                if overall.get(metric) is None:
                    failures.append(f"{name} lacks {metric}")

    if c_overall["ndcg_at_10"] < b_overall["ndcg_at_10"] - 0.02:
        failures.append(
            f"nDCG@10 regressed: {c_overall['ndcg_at_10']:.4f} < {b_overall['ndcg_at_10']:.4f} - 0.02"
        )
    if c_overall["pairwise_auc"] < b_overall["pairwise_auc"] - 0.02:
        failures.append(
            f"pairwise_auc regressed: {c_overall['pairwise_auc']:.4f} < {b_overall['pairwise_auc']:.4f} - 0.02"
        )
    if c_overall["hide_precision"] < b_overall["hide_precision"] - 0.02:
        failures.append(
            f"hide_precision regressed: {c_overall['hide_precision']:.4f} < {b_overall['hide_precision']:.4f} - 0.02"
        )
    if c_overall["hide_recall"] < b_overall["hide_recall"] - 0.02:
        failures.append(
            f"hide_recall regressed: {c_overall['hide_recall']:.4f} < {b_overall['hide_recall']:.4f} - 0.02"
        )

    b_hard_hide = baseline.get("hard_hide_recall") or {}
    c_hard_hide = report.get("hard_hide_recall") or {}
    b_by_tag = baseline.get("by_tag") or {}
    c_by_tag = report.get("by_tag") or {}
    for tag in HARD_HIDE_TAGS:
        b_tag_entry = b_hard_hide.get(tag) or b_by_tag.get(tag)
        c_tag_entry = c_hard_hide.get(tag) or c_by_tag.get(tag)
        if b_tag_entry is None and c_tag_entry is None:
            continue
        b_count = int((b_tag_entry or {}).get("count", 0))
        if b_count < MIN_HARD_HIDE_GATE_CASES:
            continue
        if c_tag_entry is None:
            failures.append(f"Missing hard-hide category {tag!r} in report")
            continue
        b_rec = b_tag_entry["hide_recall"]
        c_rec = c_tag_entry["hide_recall"]
        if c_rec < b_rec - 0.02:
            failures.append(
                f"{tag} hide_recall regressed: {c_rec:.4f} < {b_rec:.4f} - 0.02"
            )

    if c_overall["good_hidden_rate"] > b_overall["good_hidden_rate"] + 0.02:
        failures.append(
            f"good_hidden_rate regressed: {c_overall['good_hidden_rate']:.4f} > {b_overall['good_hidden_rate']:.4f} + 0.02"
        )
    if c_overall["band_error"] > b_overall["band_error"] + 0.02:
        failures.append(
            f"band_error regressed: {c_overall['band_error']:.4f} > {b_overall['band_error']:.4f} + 0.02"
        )

    # Translation-pair gates apply only when pairs exist
    has_pairs = (
        int(b_overall.get("pair_count", 0)) > 0
        and int(c_overall.get("pair_count", 0)) > 0
        and b_overall.get("de_en_parity") is not None
        and c_overall.get("de_en_parity") is not None
    )
    if has_pairs:
        if c_overall["de_en_parity"] > b_overall["de_en_parity"] + 2.0:
            failures.append(
                f"de_en_parity regressed: {c_overall['de_en_parity']:.2f} > {b_overall['de_en_parity']:.2f} + 2.0"
            )
        if (
            b_overall.get("pair_eligibility_disagreement") is not None
            and c_overall.get("pair_eligibility_disagreement") is not None
            and c_overall["pair_eligibility_disagreement"] > b_overall["pair_eligibility_disagreement"] + 0.02
        ):
            failures.append(
                "pair_eligibility_disagreement regressed: "
                f"{c_overall['pair_eligibility_disagreement']:.4f} > "
                f"{b_overall['pair_eligibility_disagreement']:.4f} + 0.02"
            )

    # Per-language AUC gap growth gate (DE vs EN)
    b_lang_gap = b_overall.get("lang_auc_gap")
    c_lang_gap = c_overall.get("lang_auc_gap")
    if b_lang_gap is not None and c_lang_gap is not None:
        if c_lang_gap > b_lang_gap + 0.05:
            failures.append(
                f"lang_auc_gap regressed: {c_lang_gap:.4f} > {b_lang_gap:.4f} + 0.05"
            )

    b_profiles = baseline.get("per_profile") or {}
    c_profiles = report.get("per_profile") or {}
    for profile_id, b_prof in sorted(b_profiles.items()):
        if int(b_prof.get("count", 0)) < MIN_PROFILE_GATE_CASES:
            continue
        c_prof = c_profiles.get(profile_id)
        if c_prof is None:
            failures.append(f"Missing profile {profile_id!r} in report")
            continue
        if c_prof["ndcg_at_10"] < b_prof["ndcg_at_10"] - 0.05:
            failures.append(
                f"per-profile nDCG@10 regressed for {profile_id}: "
                f"{c_prof['ndcg_at_10']:.4f} < {b_prof['ndcg_at_10']:.4f} - 0.05"
            )
        if c_prof["pairwise_auc"] < b_prof["pairwise_auc"] - 0.05:
            failures.append(
                f"per-profile pairwise_auc regressed for {profile_id}: "
                f"{c_prof['pairwise_auc']:.4f} < {b_prof['pairwise_auc']:.4f} - 0.05"
            )

    return failures


# Absolute acceptance thresholds for upcoming v2 scorer (user requirements 2026-11-23).
TARGET_GATE_THRESHOLDS: dict[str, tuple[str, float]] = {
    "strong_reach_80": (">=", 0.6),
    "irrelevant_below_30": (">=", 0.8),
    "max_value_share": ("<=", 0.05),
    "spread_p5_p95": (">=", 60.0),
    "lang_visa_mean_abs_delta": ("<=", 5.0),
    "lang_visa_band_jumps": ("==", 0.0),
    "hide_precision": (">=", 0.9),
    "hide_recall": (">=", 0.9),
    "good_hidden_rate": ("==", 0.0),
}


def check_target_gates(
    metrics: Mapping[str, object],
    *,
    small_sample: bool = False,
) -> list[str]:
    """Check absolute target acceptance gates against a report or its ``overall`` dict.

    ``overall`` always enforces the strict ``max_value_share <= 0.05`` gate.
    Splits (such as ``heldout``, or any caller passing ``small_sample=True``)
    use the small-sample bin bound ``max(3, ceil(0.05 * n)) / n`` where ``n``
    is ``visible_count`` (falling back to ``count`` when ``visible_count`` is
    omitted, or strict 0.05 if neither is present). Because a 0-100 integer
    scale has 101 bins, 3 coincidental ties on a small heldout split (e.g.
    3/56 = 0.0536) is ordinary sampling noise rather than a score plateau,
    while genuine bunching (e.g. 5/56 = 0.0893) still fails and large splits
    converge to 5% (e.g. 50/1000 = 0.05). No other gate is relaxed.
    """
    overall = metrics.get("overall")
    if isinstance(overall, Mapping):
        failures = [f"overall: {failure}" for failure in check_target_gates(overall, small_sample=False)]
        if "by_split" in metrics or metrics.get("split") == "all":
            by_split = metrics.get("by_split")
            heldout = by_split.get("heldout") if isinstance(by_split, Mapping) else None
            if not isinstance(heldout, Mapping):
                failures.append("Missing heldout metrics")
            else:
                failures.extend(
                    f"heldout: {failure}"
                    for failure in check_target_gates(heldout, small_sample=True)
                )
        return failures

    failures: list[str] = []
    for key, (op, threshold) in TARGET_GATE_THRESHOLDS.items():
        raw = metrics.get(key)
        if raw is None or isinstance(raw, bool) or not isinstance(raw, (int, float)):
            failures.append(f"Missing target metric {key!r}")
            continue
        val = float(raw)
        if key == "max_value_share" and small_sample:
            n_raw = metrics.get("visible_count")
            if n_raw is None:
                n_raw = metrics.get("count")
            if isinstance(n_raw, int) and not isinstance(n_raw, bool) and n_raw > 0:
                limit = max_value_share_limit(n_raw, base_share=threshold)
                # Reports round shares to 4 decimals (e.g. round(3/56, 4) == 0.0536);
                # accept up to max(limit, round(limit, 4)) so an exact allowed integer
                # bin count never trips on 4-decimal rounding while +1 job still fails.
                if val > max(limit, round(limit, 4)):
                    failures.append(
                        f"{key} above target: {val:.4f} > {limit:.4f} (n={n_raw})"
                    )
                continue
        if op == ">=" and val < threshold:
            failures.append(f"{key} below target: {val:.4f} < {threshold:.4f}")
        elif op == "<=" and val > threshold:
            failures.append(f"{key} above target: {val:.4f} > {threshold:.4f}")
        elif op == "==" and val != threshold:
            failures.append(f"{key} violates target: {val:.4f} != {threshold:.4f}")
    return failures


class TestIndependentClauseRemoval(unittest.TestCase):
    def test_v3_preserves_score_when_independent_language_or_permit_span_is_removed(self) -> None:
        pairs = evaluate_clause_removal("v3")
        self.assertGreaterEqual(len(pairs), 30)
        self.assertEqual({(row["lang"], row["kind"]) for row in pairs}, {
            ("en", "language"), ("en", "permit"), ("de", "language"), ("de", "permit"),
        })
        for row in pairs:
            with self.subTest(pair=row["id"], lang=row["lang"], kind=row["kind"]):
                self.assertTrue(row["visible"])
                self.assertLessEqual(abs(row["original"] - row["removed"]), 5)
                self.assertLessEqual(abs(score_band(row["original"]) - score_band(row["removed"])), 1)


class TestEvalDatasetIntegrity(unittest.TestCase):
    def test_public_dataset_self_check_passes(self) -> None:
        _profiles, _jobs, _labels, errors = validate_public_dataset()
        self.assertEqual(errors, [], "Public dataset validation failed:\n- " + "\n- ".join(errors))

    def test_private_dataset_self_check_passes(self) -> None:
        _require_dataset(self, "private")
        _profiles, _jobs, _labels, errors = validate_private_dataset()
        self.assertEqual(errors, [], "Private dataset validation failed:\n- " + "\n- ".join(errors))

    def test_public_profiles_and_cases_schema_and_balance(self) -> None:
        self._check_profiles_and_cases("public")

    def test_private_profiles_and_cases_schema_and_balance(self) -> None:
        _require_dataset(self, "private")
        self._check_profiles_and_cases("private")

    def _check_profiles_and_cases(self, dataset: str) -> None:
        shape = DATASET_SHAPE[dataset]
        profiles = load_profiles(dataset)
        jobs = get_dataset(dataset).load_jobs()
        group_keys, _near_pairs = group_near_duplicate_jobs(jobs)
        cases = load_cases(dataset)

        self.assertGreaterEqual(len(profiles), shape["min_profiles"], f"Too few {dataset} profiles")
        if shape["required_profile"]:
            self.assertIn(shape["required_profile"], profiles)
        for profile_id, profile in profiles.items():
            missing_keys = REQUIRED_PROFILE_KEYS - set(profile.keys())
            self.assertFalse(missing_keys, f"Profile {profile_id!r} missing keys: {missing_keys}")
            self.assertIsInstance(profile["application_details"].get("experiences"), list)
            self.assertIsInstance(profile["cv_career_facts"].get("experiences"), list)
            self.assertIsInstance(profile["cv_career_facts"].get("education"), list)

        self.assertGreaterEqual(len(cases), shape["min_cases"], f"Expected >= {shape['min_cases']} cases, got {len(cases)}")

        seen_ids: set[str] = set()
        langs: Counter[str] = Counter()
        splits: Counter[str] = Counter()
        profile_splits: dict[str, Counter[str]] = defaultdict(Counter)
        by_profile: dict[str, list[dict]] = defaultdict(list)
        all_tags: Counter[str] = Counter()

        for case in cases:
            self.assertIsInstance(case, dict)
            for req_key in ("id", "profile_id", "job_id", "lang", "split", "job", "label", "tags"):
                self.assertIn(req_key, case, f"Case missing required key {req_key!r}: {case.get('id')}")

            case_id = case["id"]
            self.assertIsInstance(case_id, str)
            self.assertTrue(case_id.strip(), "Case id must be non-empty")
            self.assertNotIn(case_id, seen_ids, f"Duplicate case id: {case_id!r}")
            seen_ids.add(case_id)

            profile_id = case["profile_id"]
            self.assertIn(profile_id, profiles, f"Unknown profile_id {profile_id!r} in case {case_id!r}")
            by_profile[profile_id].append(case)

            lang = case["lang"]
            self.assertIn(lang, {"de", "en"}, f"Invalid lang {lang!r} in case {case_id!r}")
            langs[lang] += 1

            case_split = case["split"]
            self.assertIn(case_split, {"dev", "heldout"}, f"Invalid split {case_split!r} in case {case_id!r}")
            expected_split = assign_split(group_keys[case["job_id"]])
            self.assertEqual(
                case_split,
                expected_split,
                f"Case {case_id!r} has split {case_split!r}, expected deterministic {expected_split!r}",
            )
            splits[case_split] += 1
            profile_splits[profile_id][case_split] += 1

            job = case["job"]
            self.assertIsInstance(job, dict, f"job must be a dict in {case_id!r}")
            self.assertIsInstance(job.get("title"), str, f"job.title must be a str in {case_id!r}")
            self.assertTrue(job["title"].strip(), f"job.title must be non-empty in {case_id!r}")
            self.assertIsInstance(job.get("description"), str, f"job.description must be a str in {case_id!r}")
            self.assertEqual(job.get("description_kind"), "summary")
            self.assertLessEqual(len(job["description"]), 2500)
            if "work_arrangement" in job and job["work_arrangement"] is not None:
                self.assertIn(job["work_arrangement"], {"remote", "hybrid", "onsite"})

            label = case["label"]
            self.assertIsInstance(label, dict, f"label must be a dict in {case_id!r}")
            grade = label.get("grade")
            self.assertIn(grade, {0, 1, 2, 3}, f"Invalid grade {grade!r} in {case_id!r}")
            self.assertNotIsInstance(grade, bool, f"grade must be int, not bool in {case_id!r}")
            should_hide = label.get("should_hide")
            self.assertIsInstance(should_hide, bool, f"should_hide must be bool in {case_id!r}")
            if should_hide:
                self.assertLess(
                    grade,
                    2,
                    f"Hard-incompatible should_hide case {case_id!r} must have grade < 2 (got {grade})",
                )

            tags = case["tags"]
            self.assertIsInstance(tags, list, f"tags must be a list in {case_id!r}")
            self.assertNotIn("applied", tags, f"Deprecated 'applied' tag found in {case_id!r}")
            for tag in tags:
                self.assertIsInstance(tag, str)
                all_tags[tag] += 1
                if tag in HARD_HIDE_TAGS:
                    self.assertTrue(
                        should_hide,
                        f"Case {case_id!r} tagged {tag!r} must have should_hide=True",
                    )

        # Every profile must meet the per-profile minimum, cover grades 0-3, and span both splits
        self.assertEqual(set(by_profile.keys()), set(profiles.keys()))
        for profile_id, p_cases in by_profile.items():
            self.assertGreaterEqual(
                len(p_cases),
                shape["min_cases_per_profile"],
                f"Profile {profile_id!r} has fewer than {shape['min_cases_per_profile']} cases",
            )
            grade_set = {c["label"]["grade"] for c in p_cases}
            self.assertEqual(
                grade_set,
                {0, 1, 2, 3},
                f"Profile {profile_id!r} must contain all grades 0-3, found {grade_set}",
            )
            self.assertGreater(profile_splits[profile_id]["dev"], 0, f"Profile {profile_id!r} missing dev cases")
            self.assertGreater(
                profile_splits[profile_id]["heldout"],
                0,
                f"Profile {profile_id!r} missing heldout cases",
            )

        # Heldout split ~25-35%
        heldout_ratio = splits["heldout"] / len(cases)
        self.assertGreaterEqual(heldout_ratio, 0.20, f"Heldout share too low: {heldout_ratio:.2%}")
        self.assertLessEqual(heldout_ratio, 0.40, f"Heldout share too high: {heldout_ratio:.2%}")

        # Balanced DE/EN coverage
        de_ratio = langs["de"] / len(cases)
        self.assertGreaterEqual(de_ratio, 0.40, f"German share too low: {de_ratio:.2%}")
        self.assertLessEqual(de_ratio, 0.60, f"German share too high: {de_ratio:.2%}")

        # Soft CEFR language gap category present with >= 3 cases
        self.assertGreaterEqual(
            all_tags["soft_cefr_gap"],
            MIN_HARD_HIDE_GATE_CASES,
            "Expected at least 3 soft_cefr_gap cases",
        )


class _RegressionGates:
    """Gate checks shared by the public (always) and private (when present) datasets."""

    dataset = "public"

    def _load_v3_baseline(self) -> dict:
        _require_dataset(self, self.dataset)
        path = baseline_path(self.dataset)
        if not path.exists():
            if self.dataset == "private":
                self.skipTest(
                    f"No private baseline at {path}; create it with "
                    "`python -m tests.eval.run --dataset private --write-baseline`"
                )
            self.fail(f"Missing baseline file: {path}")
        baselines = json.loads(path.read_text(encoding="utf-8"))
        self.assertIn("v3", baselines, f"No 'v3' baseline in {path}")
        return baselines["v3"]

    def test_matcher_meets_baseline_gates(self) -> None:
        _require_dataset(self, self.dataset)
        matcher_name = os.environ.get("RADIUS_EVAL_MATCHER", "v3").strip() or "v3"
        path = baseline_path(self.dataset)
        if not path.exists():
            self._load_v3_baseline()  # skips (private) or fails (public) with a clear message
        baselines = json.loads(path.read_text(encoding="utf-8"))
        baseline_key = matcher_name if matcher_name in baselines else "v3"
        self.assertIn(
            baseline_key,
            baselines,
            f"No baseline recorded for matcher {matcher_name!r} (or 'v3') in {path}",
        )

        report = evaluate(matcher_name, dataset=self.dataset, split="all")
        failures = check_regression_gates(report, baselines[baseline_key], min_pairs=MIN_PAIR_COUNT[self.dataset])
        self.assertFalse(failures, "Regression gate failure(s):\n- " + "\n- ".join(failures))

    def test_target_matchers_meet_target_gates(self) -> None:
        _require_dataset(self, self.dataset)
        raw = os.environ.get("RADIUS_EVAL_TARGET_MATCHERS", "")
        target_matchers = [item.strip() for item in raw.split(",") if item.strip()]
        if not target_matchers:
            self.skipTest(
                "RADIUS_EVAL_TARGET_MATCHERS is unset/empty; set e.g. RADIUS_EVAL_TARGET_MATCHERS=v3 "
                "to run target acceptance gates"
            )
        all_failures: list[str] = []
        for matcher_name in target_matchers:
            report = evaluate(matcher_name, dataset=self.dataset, split="all")
            for failure in check_target_gates(report):
                all_failures.append(f"[{self.dataset}/{matcher_name}] {failure}")
        self.assertFalse(all_failures, "Target gate failure(s):\n- " + "\n- ".join(all_failures))


class TestPublicEvalRegression(_RegressionGates, unittest.TestCase):
    dataset = "public"

    def test_v3_scores_from_recorded_model_outputs(self) -> None:
        self.assertIn("v3", MATCHERS)
        # Every case, not a sample: recorded outputs are used only when their versions and
        # input hashes match the current posting, CV and models.
        for case in load_cases(split="all"):
            res = get_matcher("v3")(case["job"], case["profile"])
            self.assertIsInstance(res["eligible"], bool)
            self.assertTrue(0.0 <= float(res["score"]) <= 100.0)
            self.assertFalse(res.get("pending"), f"{case['id']} needs current recorded model outputs")

    def test_public_set_keeps_translation_pair_coverage(self) -> None:
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["v3"]["overall"]
        self.assertGreaterEqual(baseline["pair_count"], MIN_PAIR_COUNT["public"])
        self.assertIsNotNone(baseline["de_en_parity"])
        self.assertIsNotNone(baseline["pair_eligibility_disagreement"])
        stub = {"overall": {"pair_count": 0, "de_en_parity": None, "pair_eligibility_disagreement": None,
                            **{key: 0.5 for key in ("ndcg_at_10", "pairwise_auc", "hide_precision", "hide_recall",
                                                    "good_hidden_rate", "band_error")}}}
        failures = check_regression_gates(stub, {"overall": dict(baseline)}, min_pairs=MIN_PAIR_COUNT["public"])
        self.assertTrue(any("report has 0 DE/EN pairs" in item for item in failures), failures)

    def test_every_public_pair_has_both_languages_and_a_shared_split(self) -> None:
        cases = load_cases("public")
        by_pair: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
        for case in cases:
            if case["pair_id"]:
                by_pair[(case["profile_id"], case["pair_id"])][case["lang"]] = case
        self.assertGreaterEqual(len(by_pair), MIN_PAIR_COUNT["public"])
        for key, langs in by_pair.items():
            self.assertEqual(set(langs), {"de", "en"}, key)
            self.assertEqual(langs["de"]["split"], langs["en"]["split"], key)
            self.assertEqual(langs["de"]["label"]["grade"], langs["en"]["label"]["grade"], key)
            self.assertEqual(langs["de"]["label"]["should_hide"], langs["en"]["label"]["should_hide"], key)

    def test_committed_baseline_holds_public_set_only(self) -> None:
        baselines = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        public_profiles = set(load_profiles("public"))
        for key, entry in baselines.items():
            self.assertEqual(entry.get("dataset"), "public", f"Baseline {key!r} is not a public-set baseline")
            self.assertLessEqual(
                set(entry.get("per_profile") or {}),
                public_profiles,
                f"Baseline {key!r} lists profiles that are not in the public set",
            )


class TestPrivateEvalRegression(_RegressionGates, unittest.TestCase):
    """Skipped unless the private real-CV dataset (and its baseline) exist locally."""

    dataset = "private"


if __name__ == "__main__":
    unittest.main()
