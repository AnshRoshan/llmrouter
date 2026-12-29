"""Stress a fixed synthetic held-out challenger without refitting or dropping evidence."""
from __future__ import annotations

import copy
from fractions import Fraction
import hashlib
import itertools
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parents[1] / "eval" / "quality"
original_path = sys.path[:]
try:
    sys.path.insert(0, str(HERE))
    import challenger as subject
finally:
    sys.path[:] = original_path


def sample(group, prior, deployed, challenger, outcome):
    return {"group_id": group, "prior_score": prior, "deployed_score": deployed,
            "challenger_score": challenger, "outcome": outcome}


def naive(rows, baseline):
    # Independent oracle: rebuild each retained cohort and subtract separate
    # squared-loss means, rather than subtracting precomputed paired totals.
    def score(cohort, field, balanced):
        def average(values):
            return sum(values) / len(values)
        if not balanced:
            return average([(Fraction(row[field]) - row["outcome"]) ** 2 for row in cohort])
        group_names = set(row["group_id"] for row in cohort)
        return average([score([r for r in cohort if r["group_id"] == g], field, False)
                        for g in group_names])

    def delta(cohort, balanced):
        return score(cohort, "challenger_score", balanced) - score(cohort, baseline, balanced)

    expected = {}
    groups = {r["group_id"] for r in rows}
    for name, balanced in (("row_weighted", False), ("group_balanced", True)):
        values = [delta([r for r in rows if r["group_id"] != omit], balanced) for omit in groups]
        expected[name] = {"full_cohort_delta": float(delta(rows, balanced)),
                          "one_group_omitted_lower": float(min(values)),
                          "one_group_omitted_upper": float(max(values)),
                          "negative_delta_omissions": sum(v < 0 for v in values),
                          "zero_delta_omissions": sum(v == 0 for v in values),
                          "positive_delta_omissions": sum(v > 0 for v in values)}
    return expected


class GroupDeletionMathTest(unittest.TestCase):
    def test_exhaustive_two_group_forecasts_and_binary_outcomes(self):
        # 54*54 cohorts, both comparisons, exact ties and wrong certainty
        # included. All labels are synthetic, complete, and never refitted.
        choices = list(itertools.product((0., .5, 1.), (0., .5, 1.), (0., .5, 1.), (0, 1)))
        for a, b in itertools.product(choices, repeat=2):
            rows = [sample("a", *a), sample("b", *b)]
            for baseline in ("prior_score", "deployed_score"):
                self.assertEqual(subject.single_group_deletion(rows, baseline), naive(rows, baseline))

    def test_uneven_group_weights_and_rename_invariance(self):
        rows = [sample("large", .5, .5, .75, 0) for _ in range(3)] + [
            sample("small-a", .5, .5, .75, 1), sample("small-b", .5, .5, .75, 1)]
        for baseline in ("prior_score", "deployed_score"):
            got = subject.single_group_deletion(rows, baseline)
            self.assertEqual(got, naive(rows, baseline))
            self.assertEqual(got["row_weighted"]["full_cohort_delta"], .1125)
            self.assertAlmostEqual(got["group_balanced"]["full_cohort_delta"], -1/48)
            self.assertEqual(got["row_weighted"]["one_group_omitted_upper"], .1875)
            self.assertEqual(got["group_balanced"]["one_group_omitted_upper"], .0625)
        renamed = [{**r, "group_id": "changed-" + r["group_id"]} for r in reversed(rows)]
        self.assertEqual(subject.group_deletion_sensitivity(renamed, True),
                         subject.group_deletion_sensitivity(rows, True))

        # Additional unequal, repeated-group cohorts with positive and negative
        # changes, tiny/subnormal scores, and perfect certainty endpoints.
        rng = random.Random(124)
        scores = (0., 5e-324, .25, .5, .75, 1.)
        for _ in range(200):
            varied = [sample(str(g), *(rng.choice(scores) for _ in range(3)), rng.randrange(2))
                      for g in range(rng.randint(2, 5)) for _ in range(rng.randint(1, 4))]
            rng.shuffle(varied)
            for name in ("prior_score", "deployed_score"):
                self.assertEqual(subject.single_group_deletion(varied, name), naive(varied, name))

    def test_robust_no_change_and_abstention(self):
        rows = [sample(g, .5, .5, .75, 1) for g in ("a", "b", "c")]
        for metric in subject.single_group_deletion(rows, "deployed_score").values():
            self.assertEqual(metric, {"full_cohort_delta": -.1875,
                                      "one_group_omitted_lower": -.1875, "one_group_omitted_upper": -.1875,
                                      "negative_delta_omissions": 3, "zero_delta_omissions": 0,
                                      "positive_delta_omissions": 0})
        equal = [sample(r["group_id"], .75, .75, .75, r["outcome"]) for r in rows]
        for metric in subject.single_group_deletion(equal, "prior_score").values():
            self.assertEqual(metric, {"full_cohort_delta": 0., "one_group_omitted_lower": 0.,
                                      "one_group_omitted_upper": 0., "negative_delta_omissions": 0,
                                      "zero_delta_omissions": 3, "positive_delta_omissions": 0})
        for data, fitted, reason in ((rows[:1], True, "too_few_declared_test_groups"),
                                     ([{**r, "outcome": None} for r in rows], True, "incomplete_test_labels"),
                                     (rows, False, "no_fitted_challenger")):
            result = subject.group_deletion_sensitivity(data, fitted)
            self.assertEqual(result["status"], "abstained")
            self.assertIn(reason, result["reasons"])
            self.assertIsNone(result["comparisons"])
        for bad in (None, -1., float("nan"), float("inf"), True):
            with self.subTest(bad=bad):
                invalid = [{**rows[0], "deployed_score": bad}, *rows[1:]]
                with self.assertRaisesRegex(ValueError, "paired valid scores"):
                    subject.single_group_deletion(invalid, "deployed_score")

    def test_exact_sign_even_when_json_delta_rounds_to_zero(self):
        # The difference of squares of the smallest subnormal and zero rounds
        # to zero in binary64, but is strictly positive as an exact ratio.
        rows = [sample(g, 0., 0., 5e-324, 0) for g in ("a", "b")]
        for metric in subject.single_group_deletion(rows, "deployed_score").values():
            self.assertEqual(metric["full_cohort_delta"], 0.)
            self.assertEqual(metric["one_group_omitted_lower"], 0.)
            self.assertEqual(metric["positive_delta_omissions"], 2)
            self.assertEqual(metric["zero_delta_omissions"], 0)


class GroupDeletionCLITest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.files = {key: folder / (key + ".json") for key in
                      ("checkpoint", "cal-manifest", "cal-labels", "test-manifest", "test-labels", "seal")}
        for key, filename in self.files.items():
            if key != "seal":
                filename.write_bytes((HERE / ("example.challenger-" + key + ".synthetic.json")).read_bytes())

    def read(self, key):
        return json.loads(self.files[key].read_bytes())

    def write(self, key, doc):
        self.files[key].write_bytes((json.dumps(doc, sort_keys=True) + "\n").encode("utf-8"))

    def cli(self, mode, stress=False):
        keys = ["checkpoint", "cal-manifest", "cal-labels", "test-manifest"]
        if mode == "evaluate":
            keys += ["seal", "test-labels"]
        args = [sys.executable, "-ISB", str(HERE / "challenger.py"), mode, *[str(self.files[k]) for k in keys]]
        if stress:
            args.append("--group-deletion-sensitivity")
        run = subprocess.run(args, check=True, capture_output=True, timeout=20)
        self.assertFalse(run.stderr)
        if mode == "fit":
            self.files["seal"].write_bytes(run.stdout)
        return run.stdout

    def test_original_frozen_fixture_reverses_without_refit(self):
        fit = self.cli("fit")
        self.assertEqual(json.loads(fit)["eighths"], 5)
        normal_bytes = self.cli("evaluate")
        normal = json.loads(normal_bytes)
        expanded = json.loads(self.cli("evaluate", stress=True))
        self.assertEqual(expanded.pop("schema"), "llmrouter-quality-challenger-group-deletion-v1")
        stress = expanded.pop("group_deletion_sensitivity")
        self.assertEqual(normal.pop("schema"), "llmrouter-quality-challenger-report-v1")
        self.assertEqual(normal, expanded)
        self.assertEqual(self.cli("evaluate"), normal_bytes)
        self.assertEqual(self.files["seal"].read_bytes(), fit)
        self.assertEqual(self.cli("fit"), fit)
        self.assertEqual((stress["status"], stress["expected_rows"], stress["known_labels"], stress["expected_groups"]),
                         ("computed", 8, 8, 8))
        self.assertNotIn("test-group-", json.dumps(stress))
        self.assertEqual(stress["reasons"], [])
        self.assertEqual(normal["metrics"]["challenger"]["brier"], .1875)
        self.assertAlmostEqual(normal["metrics"]["deployed"]["brier"], .21)
        for weighting, metric in stress["comparisons"]["deployed"].items():
            with self.subTest(weighting=weighting):
                self.assertAlmostEqual(metric["full_cohort_delta"], -.0225)
                self.assertAlmostEqual(metric["one_group_omitted_lower"], -.033214285714285714)
                self.assertAlmostEqual(metric["one_group_omitted_upper"], .009642857142857143)
                self.assertEqual((metric["negative_delta_omissions"], metric["zero_delta_omissions"],
                                  metric["positive_delta_omissions"]), (6, 0, 2))
        for metric in stress["comparisons"]["prior"].values():
            self.assertEqual(metric["negative_delta_omissions"], 8)

    def test_incomplete_singleton_and_no_candidate_are_explicit(self):
        fit = self.cli("fit")
        original = self.read("test-labels")
        partial = copy.deepcopy(original)
        partial["labels"][0]["outcome"] = None
        partial["labels"].pop()
        self.write("test-labels", partial)
        report = json.loads(self.cli("evaluate", stress=True))
        stress = report["group_deletion_sensitivity"]
        self.assertEqual((stress["status"], stress["reasons"], stress["known_labels"], stress["comparisons"]),
                         ("abstained", ["incomplete_test_labels"], 6, None))
        self.assertIsNotNone(report["challenger_minus_baseline_brier_bounds"])
        self.assertEqual(self.files["seal"].read_bytes(), fit)

        # A new invented fixture intentionally puts every test row in one
        # group. Rebind its invented judgments only after editing this fixture.
        manifest = self.read("test-manifest")
        for row in manifest["cases"]:
            row["group_id"] = "test-singleton"
        self.write("test-manifest", manifest)
        for row in original["labels"]:
            row["group_id"] = "test-singleton"
        original["manifest_sha256"] = hashlib.sha256(self.files["test-manifest"].read_bytes()).hexdigest()
        self.write("test-labels", original)
        self.assertEqual(json.loads(self.cli("fit"))["status"], "fitted")
        stress = json.loads(self.cli("evaluate", stress=True))["group_deletion_sensitivity"]
        self.assertEqual((stress["status"], stress["reasons"], stress["comparisons"]),
                         ("abstained", ["too_few_declared_test_groups"], None))

        calibration = self.read("cal-labels")
        calibration["labels"].pop()
        self.write("cal-labels", calibration)
        self.assertEqual(json.loads(self.cli("fit"))["status"], "insufficient_support")
        report = json.loads(self.cli("evaluate", stress=True))
        self.assertNotIn("challenger", report["metrics"])
        stress = report["group_deletion_sensitivity"]
        self.assertEqual(stress["reasons"], ["no_fitted_challenger", "too_few_declared_test_groups"])
        self.assertIsNone(stress["comparisons"])


if __name__ == "__main__":
    unittest.main()
