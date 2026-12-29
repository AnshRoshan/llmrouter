"""Synthetic split/fit/freeze contract through the actual isolated CLI."""
import copy
from fractions import Fraction
import hashlib
import itertools
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parents[1] / "eval" / "quality"
SCRIPT = HERE / "challenger.py"
FILES = ("checkpoint", "cal-manifest", "cal-labels", "test-manifest", "test-labels")


class ChallengerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.files = {k: root / (k + ".json") for k in (*FILES, "seal")}
        for k in FILES:
            self.files[k].write_bytes((HERE / ("example.challenger-" + k + ".synthetic.json")).read_bytes())

    def read(self, key):
        return json.loads(self.files[key].read_bytes())

    def write(self, key, value):
        self.files[key].write_bytes((json.dumps(value, sort_keys=True) + "\n").encode())

    def bind(self):
        # Only for newly authored invented fixtures. Production audit inputs may
        # not be silently rebound or recast as independently collected evidence.
        digest = lambda k: hashlib.sha256(self.files[k].read_bytes()).hexdigest()
        for phase in ("cal", "test"):
            key = phase + "-manifest"
            doc = self.read(key)
            doc["checkpoint_sha256"] = digest("checkpoint")
            self.write(key, doc)
            key = phase + "-labels"
            doc = self.read(key)
            doc["manifest_sha256"] = digest(phase + "-manifest")
            self.write(key, doc)

    def cli(self, command="fit", error=None):
        args = FILES[:4] if command == "fit" else (*FILES[:4], "seal", "test-labels")
        result = subprocess.run([sys.executable, "-IB", str(SCRIPT), command, *[str(self.files[k]) for k in args]],
                                capture_output=True, timeout=20)
        if error:
            self.assertEqual(result.returncode, 2, result.stdout[:500])
            self.assertIn(error, result.stderr.decode())
            self.assertNotIn(b"Traceback", result.stderr)
            self.assertFalse(result.stdout)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(result.stderr)
        if command == "fit":
            self.files["seal"].write_bytes(result.stdout)
        return json.loads(result.stdout)

    def test_frozen_fit_and_outcome_shift_from_actual_scorer(self):
        seal = self.cli()
        self.assertEqual((seal["status"], seal["eighths"]), ("fitted", 5))
        old = self.files["seal"].read_bytes()
        r = self.cli("evaluate")
        self.assertEqual(r["seal_sha256"], hashlib.sha256(old).hexdigest())
        self.assertAlmostEqual(r["metrics"]["deployed"]["brier"], .21)
        self.assertEqual(r["metrics"]["prior"]["brier"], .25)
        self.assertEqual(r["metrics"]["challenger"]["brier"], .1875)
        labels = self.read("test-labels")
        for row in labels["labels"]:
            row["outcome"] = 1 - row["outcome"]
        self.write("test-labels", labels)
        self.assertEqual(self.cli(), seal)
        self.assertEqual(self.files["seal"].read_bytes(), old)
        shifted = self.cli("evaluate")
        self.assertEqual(shifted["metrics"]["challenger"]["brier"], .4375)
        self.assertAlmostEqual(shifted["metrics"]["deployed"]["brier"], .61)
        self.assertEqual(shifted["metrics"]["prior"]["brier"], .25)
        for i, row in enumerate(labels["labels"]):
            row["outcome"] = int(i >= 4)
        self.write("test-labels", labels)
        ideal = self.cli("evaluate")
        self.assertEqual(ideal["metrics"]["challenger"]["brier"], .0625)
        self.assertAlmostEqual(ideal["metrics"]["deployed"]["brier"], .01)

    def test_observed_subset_does_not_replace_frozen_test_cohort(self):
        self.cli()
        doc = self.read("test-labels")
        doc["labels"] = doc["labels"][:4]
        doc["labels"][0]["outcome"] = None
        self.write("test-labels", doc)
        r = self.cli("evaluate")
        self.assertEqual((r["known_labels"], r["absent_labels"], r["explicit_unknown_labels"]), (3, 4, 1))
        # Independent exhaustive oracle for all 32 completions of the five missing
        # binary labels. Baseline uses the scorer's actual one-step float arithmetic.
        baseline = {"prior": [.5] * 8, "deployed": [.5 + .5 * -.8] * 4 + [.5 + .5 * (-.8 + 1.6)] * 4}
        for key, scores in baseline.items():
            values = []
            for unknown in itertools.product((0, 1), repeat=5):
                outcomes = [unknown[0], 0, 0, 0, *unknown[1:]]
                delta = [(Fraction(c) - y)**2 - (Fraction(b) - y)**2 for c, b, y
                         in zip([.25] * 4 + [.75] * 4, scores, outcomes)]
                values.append(float(sum(delta)/8))
            bounds = r["challenger_minus_baseline_brier_bounds"][key]["group_balanced"]
            self.assertAlmostEqual(bounds["expected_delta_lower"], min(values))
            self.assertAlmostEqual(bounds["expected_delta_upper"], max(values))
        self.write("test-labels", {**doc, "labels": []})
        empty = self.cli("evaluate")
        self.assertIsNone(empty["metrics"]["challenger"]["brier"])
        self.assertIsNone(empty["challenger_minus_baseline_brier_bounds"]["prior"]["group_balanced"]["labeled_only_delta"])

    def test_equal_group_weight_and_distinct_class_support(self):
        manifest, labels = self.read("cal-manifest"), self.read("cal-labels")
        for i in range(36):
            k = "repeat-" + str(i)
            manifest["cases"].append({**manifest["cases"][0], "case_id": k})
            labels["labels"].append({**labels["labels"][0], "case_id": k})
        self.write("cal-manifest", manifest)
        self.write("cal-labels", labels)
        self.bind()
        self.assertEqual(self.cli()["eighths"], 5)
        labels = self.read("cal-labels")
        for r in labels["labels"]:
            r["outcome"] = int(r["group_id"] == "cal-group-0")
        self.write("cal-labels", labels)
        self.assertIn("too_few_declared_groups_or_class_groups", self.cli()["reasons"])

    def test_exact_tie_prefers_larger_eighth_not_first_grid_point(self):
        # With scores 0/1 and midpoint prior, event rates 15/32 and 17/32
        # fall exactly halfway between the 0/8 and 1/8 grid predictions.
        cp = self.read("checkpoint")
        head = cp["heads"]["fixture-m"]
        head["bias"], head["weights"][-1] = -1.0, 2.0
        self.write("checkpoint", cp)
        manifest, labels = self.read("cal-manifest"), self.read("cal-labels")
        samples, judgments = [], []
        for i in range(64):
            j, k = (4 if i >= 32 else 0), "tie-" + str(i)
            ident = {"case_id": k, "group_id": k}
            samples.append({**manifest["cases"][j], **ident})
            judgments.append({**labels["labels"][j], **ident, "outcome": int(i % 32 < (17 if i >= 32 else 15))})
        self.write("cal-manifest", {**manifest, "cases": samples})
        self.write("cal-labels", {**labels, "labels": judgments})
        self.bind()
        self.assertEqual(self.cli()["eighths"], 1)

    def test_incomplete_calibration_abstains_and_does_not_replace_scores(self):
        labels = self.read("cal-labels")
        labels["labels"][0]["outcome"] = None
        labels["labels"].pop()
        self.write("cal-labels", labels)
        seal = self.cli()
        self.assertEqual((seal["status"], seal["eighths"]), ("insufficient_support", None))
        self.assertIn("incomplete_calibration_labels", seal["reasons"])
        report = self.cli("evaluate")
        self.assertNotIn("challenger", report["metrics"])
        self.assertIsNone(report["challenger_minus_baseline_brier_bounds"])
        self.assertEqual(report["metrics"]["prior"]["brier"], .25)

    def test_sparse_head_and_constant_scores_abstain(self):
        source = self.read("checkpoint")
        for case in ("absent", "zero", "constant"):
            with self.subTest(case=case):
                cp = copy.deepcopy(source)
                head = cp["heads"]["fixture-m"]
                if case == "absent":
                    del cp["heads"]["fixture-m"]
                elif case == "zero":
                    head["samples"] = 0
                else:
                    head["weights"] = [0.0] * len(head["weights"])
                self.write("checkpoint", cp)
                self.bind()
                seal = self.cli()
                self.assertIsNone(seal["eighths"])
                self.assertIn("no_score_variation", seal["reasons"])
                if case != "constant":
                    self.assertIn("absent_or_zero_support_head", seal["reasons"])

    def test_declared_split_and_single_scope_required_even_without_test_labels(self):
        self.files["test-labels"].unlink()
        self.assertEqual(self.cli()["status"], "fitted")
        manifest = self.read("test-manifest")
        for field, value, message in [
            ("case_id", "cal-case-0", "case ID overlap"),
            ("group_id", "cal-group-0", "group overlap"),
            ("group_id", "invented-training-only", "training groups"),
        ]:
            with self.subTest(field=field, value=value):
                doc = copy.deepcopy(manifest)
                doc["cases"][0][field] = value
                self.write("test-manifest", doc)
                self.cli(error=message)
        for field, value, message in [
            ("training_group_ids", ["different"], "training attestations differ"),
            ("priors_id", "different", "identical declared"),
            ("dataset_id", "invented-shrinkage-cal", "separate dataset IDs"),
            ("evidence", "external", "synthetic fixtures only"),
        ]:
            with self.subTest(field=field):
                self.write("test-manifest", {**manifest, field: value})
                self.cli(error=message)

    def test_refuse_changed_seal_changed_input_and_evaluator(self):
        seal = self.cli()
        self.write("seal", {**seal, "eighths": 1})
        self.cli("evaluate", error="seal differs")
        self.cli()
        test = self.read("test-labels")
        self.write("test-labels", {**test, "evaluator": "different"})
        self.cli("evaluate", error="evaluator/rubric mismatch")
        self.write("test-labels", {**test, "rubric": "different"})
        self.cli("evaluate", error="evaluator/rubric mismatch")
        self.write("test-labels", {**test, "manifest_sha256": "0"*64})
        self.cli("evaluate", error="content hash mismatch")
        cal = self.read("cal-labels")
        cal["labels"][0]["outcome"] = 0
        self.write("cal-labels", cal)
        self.cli("evaluate", error="seal differs")


if __name__ == "__main__":
    unittest.main()
