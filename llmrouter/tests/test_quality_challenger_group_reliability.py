"""Known-label grouped reliability on the existing frozen synthetic challenger."""
from __future__ import annotations

import hashlib
import itertools
import json
from fractions import Fraction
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


def row(group, score, outcome):
    return {"group_id": group, "outcome": outcome, "prior_score": score,
            "deployed_score": score, "challenger_score": score}


def naive(rows):
    """Equal-weight each present group's separate per-bin contributions."""
    edges = (0., .2, .4, .6, .8, 1.)
    known = [r for r in rows if r["outcome"] is not None]
    groups = set(r["group_id"] for r in known)
    by_group = [[r for r in known if r["group_id"] == g] for g in groups]
    if not groups:
        return None
    # Independently average per-group fractions/sums within bins, then divide
    # their mean contributions by bin mass. Do not re-normalize whole groups
    # equally inside each bin.
    result, gaps = [], []
    for i, (lower, upper) in enumerate(zip(edges, edges[1:])):
        inside = lambda r: lower <= r["prior_score"] and (r["prior_score"] < upper
                                                            or (i == 4 and r["prior_score"] == upper))
        buckets = [[r for r in g if inside(r)] for g in by_group]
        mass = sum(Fraction(len(bucket), len(g)) for g, bucket in zip(by_group, buckets)) / len(groups)
        x = sum((sum((Fraction(r["prior_score"]) for r in bucket), Fraction(0)) / len(g))
                 for g, bucket in zip(by_group, buckets)) / len(groups)
        y = sum(Fraction(sum(r["outcome"] for r in bucket), len(g))
                for g, bucket in zip(by_group, buckets)) / len(groups)
        result.append((float(mass), float(x / mass) if mass else None,
                       float(y / mass) if mass else None, sum(map(len, buckets)),
                       sum(bool(bucket) for bucket in buckets)))
        gaps.append(mass * abs(x / mass - y / mass) if mass else Fraction(0))
    return result, float(sum(gaps))


class GroupReliabilityMathTest(unittest.TestCase):
    def test_known_global_weights_with_group_across_bins_and_unknowns(self):
        rows = [row("a", .25, 0), row("a", .75, 1), row("a", .5, None),
                row("b", .75, 0), row("unknown", .25, None)]
        r = subject.group_weighted_reliability(rows, True)
        self.assertEqual((r["expected_rows"], r["known_labels"], r["missing_labels"],
                          r["expected_groups"], r["labeled_groups"], r["fully_labeled_groups"]),
                         (5, 3, 2, 3, 2, 1))
        forecast = r["forecasts"]["challenger"]
        self.assertEqual(forecast["group_weighted_bin_gap"], .375)
        lo, hi = forecast["reliability_bins"][1], forecast["reliability_bins"][3]
        self.assertEqual((lo["mass"], lo["weighted_mean_score"], lo["weighted_observed_success_fraction"],
                          lo["rows"], lo["groups"]), (.25, .25, 0., 1, 1))
        self.assertEqual((hi["mass"], hi["weighted_mean_score"], hi["weighted_observed_success_fraction"],
                          hi["rows"], hi["groups"]), (.75, .75, 1/3, 2, 2))
        for b in (forecast["reliability_bins"][0], forecast["reliability_bins"][2],
                  forecast["reliability_bins"][4]):
            self.assertEqual(b["mass"], 0.)
            self.assertIsNone(b["weighted_mean_score"])
            self.assertIsNone(b["weighted_observed_success_fraction"])
        self.assertEqual(subject.group_weighted_reliability(list(reversed(rows)), True), r)
        # Renaming task groups, or duplicating ALL known rows of one group
        # equally, leaves its mass/means unchanged (except row counts).
        renamed = [{**x, "group_id": "new-" + x["group_id"]} for x in rows]
        self.assertEqual(subject.group_weighted_reliability(renamed, True), r)
        duplicated = rows + [row("a", .25, 0), row("a", .75, 1)]
        dup = subject.group_weighted_reliability(duplicated, True)["forecasts"]["challenger"]
        self.assertEqual(dup["group_weighted_bin_gap"], .375)
        self.assertEqual([b["mass"] for b in dup["reliability_bins"]],
                         [b["mass"] for b in forecast["reliability_bins"]])

    def test_independent_small_cohort_oracle_and_exact_bin_edges(self):
        # All five boundaries incl. 0 and 1, unknown labels within groups,
        # uneven group sizes. Independent from implementation's bin index.
        scores = (0., .2, .4, .6, .8, 1.)
        choices = list(itertools.product(scores, (0, 1, None)))
        for a, b in itertools.product(choices, repeat=2):
            rows = [row("a", *a), row("a", .75, 1), row("b", *b), row("c", 1., None)]
            expected_bins, gap = naive(rows)
            got = subject.group_weighted_reliability(rows, True)
            for f in got["forecasts"].values():
                self.assertEqual(f["group_weighted_bin_gap"], gap)
                self.assertEqual([(r["mass"], r["weighted_mean_score"], r["weighted_observed_success_fraction"],
                                   r["rows"], r["groups"]) for r in f["reliability_bins"]], expected_bins)

    def test_empty_labels_or_no_fitted_candidate_are_not_invented(self):
        rows = [row("a", .25, None), row("b", .75, None)]
        report = subject.group_weighted_reliability(rows, True)
        self.assertEqual((report["labeled_groups"], report["known_labels"]), (0, 0))
        self.assertEqual(set(report["forecasts"]), {"prior", "deployed", "challenger"})
        for f in report["forecasts"].values():
            self.assertIsNone(f["group_weighted_bin_gap"])
            for b in f["reliability_bins"]:
                self.assertEqual((b["rows"], b["groups"]), (0, 0))
                self.assertIsNone(b["mass"])
                self.assertIsNone(b["weighted_mean_score"])
                self.assertIsNone(b["weighted_observed_success_fraction"])
        self.assertEqual(set(subject.group_weighted_reliability(rows, False)["forecasts"]), {"prior", "deployed"})
        for bad in (None, -1., 1.01, True, float("inf"), float("nan")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "paired valid forecasts"):
                subject.group_weighted_reliability([{**rows[0], "challenger_score": bad}, rows[1]], True)
        with self.assertRaisesRegex(ValueError, "known binary judgments"):
            subject.group_weighted_reliability([row("a", .5, True)], True)


class GroupReliabilityCLITest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.files = {name: self.dir / (name + ".json") for name in
                      ("checkpoint", "cal-manifest", "cal-labels", "test-manifest", "test-labels", "seal")}
        for name, dest in self.files.items():
            if name != "seal":
                dest.write_bytes((HERE / ("example.challenger-" + name + ".synthetic.json")).read_bytes())

    def read(self, key):
        return json.loads(self.files[key].read_bytes())

    def write(self, key, doc):
        self.files[key].write_bytes((json.dumps(doc, sort_keys=True) + "\n").encode())

    def cli(self, mode, *flags):
        keys = ["checkpoint", "cal-manifest", "cal-labels", "test-manifest"]
        if mode == "evaluate":
            keys += ["seal", "test-labels"]
        cmd = [sys.executable, "-ISB", str(HERE / "challenger.py"), mode,
               *(str(self.files[key]) for key in keys), *flags]
        r = subprocess.run(cmd, capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        self.assertFalse(r.stderr)
        if mode == "fit":
            self.files["seal"].write_bytes(r.stdout)
        return r.stdout

    def test_predeclared_repeated_fixture_row_gap_zero_group_gap_positive(self):
        manifest, labels = self.read("test-manifest"), self.read("test-labels")
        # Predeclare invented related task groups before the seal. Keep all
        # eight original synthetic feature vectors and outcomes unchanged.
        for i, case in enumerate(manifest["cases"]):
            case["group_id"] = ("repeat-low" if i in (1, 2, 3) else "repeat-high" if i in (5, 6, 7)
                                else "singleton-" + str(i))
        by_id = {case["case_id"]: case["group_id"] for case in manifest["cases"]}
        self.write("test-manifest", manifest)
        seal_raw = self.cli("fit")
        self.assertEqual(json.loads(seal_raw)["eighths"], 5)
        for label in labels["labels"]:
            label["group_id"] = by_id[label["case_id"]]
        labels["manifest_sha256"] = hashlib.sha256(self.files["test-manifest"].read_bytes()).hexdigest()
        self.write("test-labels", labels)

        baseline = self.cli("evaluate")
        enhanced_raw = self.cli("evaluate", "--group-weighted-reliability")
        enhanced = json.loads(enhanced_raw)
        self.assertEqual(enhanced["schema"], subject.GROUP_RELIABILITY_REPORT)
        self.assertEqual(enhanced["metrics"]["challenger"]["row_weighted_bin_gap"], 0.)
        self.assertEqual(enhanced["metrics"]["challenger"]["brier"], .1875)
        self.assertEqual(enhanced["metrics"]["challenger"]["group_balanced_brier"], .3125)
        r = enhanced["group_weighted_reliability"]
        self.assertEqual((r["known_labels"], r["labeled_groups"], r["expected_groups"]), (8, 4, 4))
        self.assertEqual(r["forecasts"]["prior"]["group_weighted_bin_gap"], 0.)
        self.assertAlmostEqual(r["forecasts"]["deployed"]["group_weighted_bin_gap"], .4)
        self.assertEqual(r["forecasts"]["challenger"]["group_weighted_bin_gap"], .25)
        bins = r["forecasts"]["challenger"]["reliability_bins"]
        for index, score in ((1, .25), (3, .75)):
            b = bins[index]
            self.assertEqual((b["mass"], b["weighted_mean_score"], b["weighted_observed_success_fraction"],
                              b["rows"], b["groups"]), (.5, score, .5, 4, 2))
        self.assertEqual(self.cli("evaluate", "--group-weighted-reliability"), enhanced_raw)
        self.assertEqual(self.files["seal"].read_bytes(), seal_raw)
        # Both the default and prior opt-in diagnostic retain their exact
        # previous output objects; combined mode keeps each additional view.
        original = json.loads(baseline)
        enhanced.pop("group_weighted_reliability")
        enhanced["schema"] = original["schema"]
        self.assertEqual(enhanced, original)
        self.assertEqual(self.cli("evaluate"), baseline)
        deletion = self.cli("evaluate", "--group-deletion-sensitivity")
        combined = json.loads(self.cli("evaluate", "--group-deletion-sensitivity", "--group-weighted-reliability"))
        combined.pop("group_weighted_reliability")
        combined["schema"] = subject.GROUP_DELETION_REPORT
        self.assertEqual(combined, json.loads(deletion))

    def test_partial_and_no_test_labels_then_no_fitted_head(self):
        self.cli("fit")
        labels = self.read("test-labels")
        labels["labels"] = labels["labels"][:4]
        labels["labels"][0]["outcome"] = None
        self.write("test-labels", labels)
        r = json.loads(self.cli("evaluate", "--group-weighted-reliability"))
        diagnostic = r["group_weighted_reliability"]
        self.assertEqual((diagnostic["known_labels"], diagnostic["missing_labels"],
                          diagnostic["labeled_groups"], diagnostic["expected_groups"]), (3, 5, 3, 8))
        low = diagnostic["forecasts"]["challenger"]["reliability_bins"][1]
        self.assertEqual((low["rows"], low["groups"], low["mass"],
                          low["weighted_observed_success_fraction"]), (3, 3, 1., 0.))
        self.assertIn("challenger_minus_baseline_brier_bounds", r)
        self.write("test-labels", {**labels, "labels": []})
        empty = json.loads(self.cli("evaluate", "--group-weighted-reliability"))
        self.assertIsNone(empty["group_weighted_reliability"]["forecasts"]["challenger"]["group_weighted_bin_gap"])
        cal = self.read("cal-labels")
        cal["labels"][0]["outcome"] = None
        self.write("cal-labels", cal)
        seal = json.loads(self.cli("fit"))
        self.assertEqual(seal["status"], "insufficient_support")
        no_fit = json.loads(self.cli("evaluate", "--group-weighted-reliability"))
        self.assertEqual(set(no_fit["group_weighted_reliability"]["forecasts"]), {"prior", "deployed"})
        self.assertNotIn("challenger", no_fit["metrics"])
