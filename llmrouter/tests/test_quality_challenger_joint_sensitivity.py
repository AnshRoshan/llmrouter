"""Joint finite-cohort stress controls for the fixed synthetic challenger."""
from __future__ import annotations

from fractions import Fraction
import itertools
import json
from pathlib import Path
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


def brute(rows, baseline, weighting):
    """Independent exhaustive oracle: enumerate retained cohorts and completions."""
    def attainable(retained):
        unknown = [i for i, row in enumerate(retained) if row["outcome"] is None]
        values = []
        for bits in itertools.product((0, 1), repeat=len(unknown)):
            choices = dict(zip(unknown, bits))
            groups = {}
            for i, row in enumerate(retained):
                y = choices[i] if i in choices else row["outcome"]
                delta = (Fraction(row["challenger_score"]) - y) ** 2 - (Fraction(row[baseline]) - y) ** 2
                groups.setdefault(row["group_id"], []).append(delta)
            if weighting == "row_weighted":
                values.append(sum(sum(g) for g in groups.values()) / len(retained))
            else:
                values.append(sum(sum(g) / len(g) for g in groups.values()) / len(groups))
        return min(values), max(values)
    full = attainable(rows)
    omissions = [attainable([r for r in rows if r["group_id"] != g])
                 for g in {r["group_id"] for r in rows}]
    negative = sum(hi < 0 for _, hi in omissions)
    zero = sum(lo == hi == 0 for lo, hi in omissions)
    positive = sum(lo > 0 for lo, _ in omissions)
    return {"full_cohort_lower": float(full[0]), "full_cohort_upper": float(full[1]),
            "one_group_omitted_lower": float(min(lo for lo, _ in omissions)),
            "one_group_omitted_upper": float(max(hi for _, hi in omissions)),
            "guaranteed_negative_delta_omissions": negative,
            "guaranteed_zero_delta_omissions": zero,
            "guaranteed_positive_delta_omissions": positive,
            "sign_unresolved_omissions": len(omissions) - negative - zero - positive}


class JointBoundsTest(unittest.TestCase):
    def test_exhaustive_binary_completions_and_group_omissions(self):
        # Unequal repeated-group sizes, score certainty, mixed forecasts and
        # fully unknown groups. Enumerate every known/unknown assignment.
        profiles = [
            [("a", .5, .75, .25), ("a", .25, .25, .5), ("b", .5, .25, .25), ("c", .5, .75, .75)],
            [("a", 0., 1., .25), ("a", 1., 0., .75), ("b", .5, .5, .5), ("c", 0., 0., 5e-324)],
            [("a", .5, .5, .5), ("b", .5, .5, .5), ("b", .5, .5, .5), ("c", .5, .5, .5)],
        ]
        for profile in profiles:
            for ys in itertools.product((None, 0, 1), repeat=len(profile)):
                rows = [sample(*values, y) for values, y in zip(profile, ys)]
                for baseline in ("prior_score", "deployed_score"):
                    actual = subject.single_group_deletion_with_missing(rows, baseline)
                    for weighting in ("row_weighted", "group_balanced"):
                        self.assertEqual(actual[weighting], brute(rows, baseline, weighting))
                    if all(y is not None for y in ys):
                        existing = subject.single_group_deletion(rows, baseline)
                        for weighting, old in existing.items():
                            new = actual[weighting]
                            self.assertEqual(new["full_cohort_lower"], old["full_cohort_delta"])
                            self.assertEqual(new["full_cohort_upper"], old["full_cohort_delta"])
                            for key in ("one_group_omitted_lower", "one_group_omitted_upper"):
                                self.assertEqual(new[key], old[key])
                            for sign in ("negative", "zero", "positive"):
                                self.assertEqual(new[f"guaranteed_{sign}_delta_omissions"], old[f"{sign}_delta_omissions"])
                            self.assertEqual(new["sign_unresolved_omissions"], 0)

    def test_favorable_full_bound_can_reverse_on_omission(self):
        rows = [sample("a", .5, .5, .25, 0), sample("b", .5, .5, .25, 0),
                sample("c", .5, .5, .25, None)]
        for metric in subject.single_group_deletion_with_missing(rows, "prior_score").values():
            self.assertEqual(metric, {"full_cohort_lower": -.1875,
                                      "full_cohort_upper": float(Fraction(-1,48)),
                                      "one_group_omitted_lower": -.1875,
                                      "one_group_omitted_upper": .0625,
                                      "guaranteed_negative_delta_omissions": 1,
                                      "guaranteed_zero_delta_omissions": 0,
                                      "guaranteed_positive_delta_omissions": 0,
                                      "sign_unresolved_omissions": 2})
        original = subject.group_deletion_sensitivity(rows, True)
        self.assertEqual(original["reasons"], ["incomplete_test_labels"])
        report = subject.joint_group_missing_sensitivity(rows, True)
        self.assertEqual((report["status"], report["known_labels"], report["missing_labels"]), ("computed", 2, 1))
        self.assertEqual(report, subject.joint_group_missing_sensitivity(list(reversed(rows)), True))

    def test_abstention_validation_and_exact_sign(self):
        rows = [sample("a", 0., 0., 5e-324, 0), sample("b", 0., 0., 5e-324, 0)]
        for metric in subject.single_group_deletion_with_missing(rows, "prior_score").values():
            self.assertEqual(metric["one_group_omitted_lower"], 0.)
            self.assertEqual(metric["guaranteed_positive_delta_omissions"], 2)
        for data, fitted, reason in ((rows[:1], True, "too_few_declared_test_groups"),
                                     (rows, False, "no_fitted_challenger")):
            result = subject.joint_group_missing_sensitivity(data, fitted)
            self.assertEqual(result["status"], "abstained")
            self.assertIn(reason, result["reasons"])
            self.assertIsNone(result["comparisons"])
        for field, bad in (("outcome", True), ("outcome", 2), ("prior_score", float("nan")),
                           ("challenger_score", None), ("prior_score", -1.)):
            invalid = [{**rows[0], field: bad}, rows[1]]
            with self.assertRaises(ValueError):
                subject.single_group_deletion_with_missing(invalid, "prior_score")


class JointBoundsCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.files = {key: Path(temp.name) / (key + ".json") for key in
                      ("checkpoint", "cal-manifest", "cal-labels", "test-manifest", "test-labels", "seal")}
        for key, path in self.files.items():
            if key != "seal":
                path.write_bytes((HERE / ("example.challenger-" + key + ".synthetic.json")).read_bytes())

    def run_cli(self, mode, *flags, valid=True):
        keys = ["checkpoint", "cal-manifest", "cal-labels", "test-manifest"]
        if mode == "evaluate":
            keys += ["seal", "test-labels"]
        result = subprocess.run([sys.executable, "-ISB", str(HERE / "challenger.py"), mode,
                                 *[str(self.files[k]) for k in keys], *flags],
                                capture_output=True, timeout=20)
        if not valid:
            self.assertEqual(result.returncode, 2)
            self.assertFalse(result.stdout)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(result.stderr)
        if mode == "fit":
            self.files["seal"].write_bytes(result.stdout)
        return result.stdout

    def test_opt_in_preserves_existing_fit_and_reports_with_missing_labels(self):
        fit = self.run_cli("fit")
        self.assertEqual(json.loads(fit)["eighths"], 5)
        flags = ("--group-deletion-sensitivity", "--group-weighted-reliability")
        before = self.run_cli("evaluate", *flags)
        expanded = json.loads(self.run_cli("evaluate", *flags, "--joint-group-missing-sensitivity"))
        old = json.loads(before)
        self.assertEqual(expanded.pop("schema"), "llmrouter-quality-challenger-joint-sensitivity-v1")
        old.pop("schema")
        joint = expanded.pop("joint_group_missing_sensitivity")
        self.assertEqual(expanded, old)
        self.assertEqual(joint["status"], "computed")
        self.assertNotIn("test-group-", json.dumps(joint))
        self.assertEqual(self.run_cli("evaluate", *flags), before)
        self.assertEqual(self.run_cli("fit"), fit)
        doc = json.loads(self.files["test-labels"].read_bytes())
        doc["labels"][0]["outcome"] = None
        doc["labels"].pop()
        self.files["test-labels"].write_text(json.dumps(doc), encoding="utf-8")
        baseline = self.run_cli("evaluate")
        augmented = json.loads(self.run_cli("evaluate", "--joint-group-missing-sensitivity"))
        result = augmented.pop("joint_group_missing_sensitivity")
        augmented.pop("schema")
        original = json.loads(baseline); original.pop("schema")
        self.assertEqual(augmented, original)
        self.assertEqual((result["status"], result["known_labels"], result["missing_labels"]), ("computed",6,2))
        self.assertEqual(self.run_cli("evaluate"), baseline)
        self.assertEqual(self.files["seal"].read_bytes(), fit)
        # Existing validation must reject mismatched bindings before any report.
        doc["manifest_sha256"] = "0" * 64
        self.files["test-labels"].write_text(json.dumps(doc), encoding="utf-8")
        self.run_cli("evaluate", "--joint-group-missing-sensitivity", valid=False)


if __name__ == "__main__":
    unittest.main()
