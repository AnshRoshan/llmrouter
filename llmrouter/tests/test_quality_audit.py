"""Source-checkout score diagnostics; all examples are synthetic and keyless."""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parents[1] / "eval" / "quality"
SCRIPT = HERE / "audit.py"


class QualityAuditTest(unittest.TestCase):
    def setUp(self):
        self.checkpoint_bytes = (HERE / "example.checkpoint.synthetic.json").read_bytes()
        self.manifest = json.loads((HERE / "example.manifest.synthetic.json").read_text(encoding="utf-8"))
        self.labels = json.loads((HERE / "example.matched-labels.synthetic.json").read_text(encoding="utf-8"))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def checkpoint_change(self, change):
        checkpoint = json.loads(self.checkpoint_bytes)
        change(checkpoint)
        self.checkpoint_bytes = json.dumps(checkpoint).encode("utf-8")
        self.manifest["checkpoint_sha256"] = hashlib.sha256(self.checkpoint_bytes).hexdigest()

    def cli(self, *, status=0, raw_manifest=None, raw=False, bind_fixture_labels=True):
        manifest = self.directory / "manifest.json"
        labels = self.directory / "labels.json"
        checkpoint = self.directory / "checkpoint.json"
        manifest_bytes = (json.dumps(self.manifest) if raw_manifest is None else raw_manifest).encode("utf-8")
        manifest.write_bytes(manifest_bytes)
        fixture_labels = copy.deepcopy(self.labels)
        # Most tests construct new synthetic manifests and labels in memory;
        # an external labels producer must bind its own exact frozen manifest.
        if bind_fixture_labels:
            fixture_labels["manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
        labels.write_bytes(json.dumps(fixture_labels).encode("utf-8"))
        checkpoint.write_bytes(self.checkpoint_bytes)
        result = subprocess.run([sys.executable, "-IB", str(SCRIPT), str(manifest), str(checkpoint), str(labels)],
                                text=True, capture_output=True, check=False, timeout=20)
        self.assertEqual(result.returncode, status, result.stderr + result.stdout[:500])
        if status:
            self.assertFalse(result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            return result.stderr
        self.assertFalse(result.stderr)
        return result.stdout if raw else json.loads(result.stdout)

    def test_actual_score_known_calibration_and_prior_comparison(self):
        report = self.cli()
        self.assertEqual(report["interpretation"], "heuristic_scores_as_candidate_forecasts_only")
        self.assertEqual(report["split"], {"provenance": "caller_attested_not_authenticated", "training_groups": 2,
                                           "evaluation_groups": 8, "declared_overlap": 0})
        self.assertEqual([c["deployed_score"] for c in report["cases"]], [.25] * 4 + [.75] * 4)
        overall = report["overall"]
        self.assertEqual((overall["expected_rows"], overall["labeled_rows"], overall["fully_labeled_groups"]), (8, 8, 8))
        self.assertEqual(overall["deployed"]["brier"], .1875)
        self.assertEqual(overall["deployed"]["group_balanced_brier"], .1875)
        self.assertEqual(overall["deployed"]["row_weighted_bin_gap"], 0)
        self.assertAlmostEqual(overall["deployed"]["log_loss"], -(3 * math.log(.75) + math.log(.25)) / 4)
        self.assertEqual(overall["prior"]["brier"], .25)
        self.assertAlmostEqual(overall["prior"]["log_loss"], -math.log(.5))
        occupied = [b for b in overall["deployed"]["reliability_bins"] if b["rows"]]
        self.assertEqual([(b["rows"], b["groups"], b["mean_score"], b["observed_success_fraction"]) for b in occupied],
                         [(4, 4, .25, .25), (4, 4, .75, .75)])
        self.assertEqual([s["workload"] for s in report["by_model_workload"]], ["chat", "code"])
        self.assertTrue(all(s["labeled_rows"] == 4 for s in report["by_model_workload"]))
        self.assertEqual(self.cli(raw=True), self.cli(raw=True))

    def test_separate_adverse_fixture_keeps_scores_but_changes_observed_frequency(self):
        before = self.cli()
        self.manifest = json.loads((HERE / "example.shifted-manifest.synthetic.json").read_text(encoding="utf-8"))
        self.labels = json.loads((HERE / "example.shifted-labels.synthetic.json").read_text(encoding="utf-8"))
        shifted = self.cli()
        self.assertNotEqual(before["dataset_id"], shifted["dataset_id"])
        self.assertEqual(before["checkpoint_sha256"], shifted["checkpoint_sha256"])
        self.assertEqual([r["deployed_score"] for r in before["cases"]], [r["deployed_score"] for r in shifted["cases"]])
        self.assertEqual(shifted["overall"]["deployed"]["brier"], .4375)
        self.assertEqual(shifted["overall"]["deployed"]["row_weighted_bin_gap"], .5)
        self.assertAlmostEqual(shifted["overall"]["deployed"]["log_loss"], -(3 * math.log(.25) + math.log(.75)) / 4)
        self.assertEqual(shifted["overall"]["prior"]["brier"], .25)

    def test_missing_labels_and_no_head_never_get_invented_quality(self):
        self.labels["labels"][0]["outcome"] = None
        self.labels["labels"].pop(1)
        case = dict(self.manifest["cases"][2], case_id="new-case", group_id="new-group", model_id="no-head")
        self.manifest["cases"].append(case)
        self.manifest["priors"].append({"model_id": "no-head", "workload": "chat", "score": .6})
        self.labels["labels"].append({**{k: case[k] for k in ("case_id", "group_id", "model_id", "workload")}, "outcome": 1})
        report = self.cli()
        overall = report["overall"]
        self.assertEqual((overall["expected_rows"], overall["labeled_rows"], overall["missing_labels"]), (9, 7, 2))
        self.assertEqual(overall["labeled_groups"], 7)
        self.assertEqual((overall["absent_label_rows"], overall["explicit_unknown_labels"]), (1, 1))
        self.assertEqual(overall["prior_fallback_rows"], 1)
        self.assertFalse(overall["complete_label_coverage"])
        fallback = next(r for r in report["cases"] if r["model_id"] == "no-head")
        self.assertFalse(fallback["head_present"])
        self.assertIsNone(fallback["head_samples"])
        self.assertEqual(fallback["prior_score"], fallback["deployed_score"])
        self.assertEqual(fallback["deployed_score"], .6)
        self.labels["labels"] = []
        empty = self.cli()["overall"]
        self.assertEqual(empty["missing_labels"], 9)
        self.assertEqual(empty["labeled_groups"], 0)
        for key in ("prior", "deployed"):
            self.assertIsNone(empty[key]["log_loss"])
            self.assertIsNone(empty[key]["brier"])
            self.assertIsNone(empty[key]["group_balanced_brier"])
            self.assertIsNone(empty[key]["row_weighted_bin_gap"])

    def test_repeated_groups_have_separate_group_balanced_diagnostics(self):
        for case, label in zip(self.manifest["cases"][:3], self.labels["labels"][:3]):
            case["group_id"] = label["group_id"] = "repeat-group"
        overall = self.cli()["overall"]
        self.assertEqual((overall["expected_groups"], overall["labeled_groups"], overall["largest_labeled_group_rows"]), (6, 6, 3))
        self.assertEqual(overall["deployed"]["brier"], .1875)
        self.assertAlmostEqual(overall["deployed"]["group_balanced_brier"], (.0625 + .5625 + .75) / 6)
        self.labels["labels"][0]["outcome"] = None  # a partially observed group remains distinct
        overall = self.cli()["overall"]
        self.assertEqual((overall["labeled_groups"], overall["fully_labeled_groups"]), (6, 5))

    def test_wrong_certainty_is_explicit_infinite_not_clipped(self):
        for bias, prediction in [(10, 1.0), (-10, 0.0)]:
            with self.subTest(bias=bias):
                self.checkpoint_change(lambda obj: obj["heads"]["fixture-m"].update(bias=bias))
                report = self.cli()
                self.assertTrue(all(r["deployed_score"] == prediction for r in report["cases"]))
                overall = report["overall"]
                self.assertEqual(overall["deployed"]["wrong_certainty_rows"], 4)
                self.assertEqual(overall["deployed"]["brier"], .5)
                self.assertIsNone(overall["deployed"]["log_loss"])
                self.assertIsNone(overall["deployed"]["group_balanced_log_loss"])
                self.assertEqual(overall["deployed"]["reliability_bins"][4 if prediction else 0]["rows"], 8)
                self.assertIsNotNone(overall["prior"]["log_loss"])
        for label in self.labels["labels"]:
            label["outcome"] = 0
        exact = self.cli()["overall"]["deployed"]
        self.assertEqual(exact["log_loss"], 0)
        self.assertEqual(exact["brier"], 0)
        self.assertEqual(exact["wrong_certainty_rows"], 0)

    def test_zero_sample_head_retains_prior(self):
        self.checkpoint_change(lambda obj: obj["heads"]["fixture-m"].update(samples=0))
        report = self.cli()
        self.assertEqual(report["overall"]["zero_sample_head_rows"], 8)
        self.assertEqual(report["overall"]["prior_fallback_rows"], 8)
        self.assertEqual(report["overall"]["prior"], report["overall"]["deployed"])

    def test_manifest_and_label_ambiguities_rejected(self):
        # Keep the broad input-mutation matrix inexpensive; actual CLI failure
        # behavior is separately exercised by the hash/bounds test and below.
        spec = importlib.util.spec_from_file_location("quality_audit_test_subject", SCRIPT)
        subject = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(subject)
        original = copy.deepcopy((self.manifest, self.labels))
        changes = (
            lambda m, l: m["training_group_ids"].append(m["cases"][0]["group_id"]),
            lambda m, l: m.update(training_group_ids=[]),
            lambda m, l: m["cases"].append(m["cases"][0]),
            lambda m, l: m["priors"].append(m["priors"][0]),
            lambda m, l: m["priors"].pop(0),
            lambda m, l: m["priors"][0].update(score=-1),
            lambda m, l: m["cases"][0]["features"].pop(),
            lambda m, l: m["cases"][0]["features"].__setitem__(1, 0),
            lambda m, l: m["cases"][0]["features"].__setitem__(6, True),
            lambda m, l: m["cases"][0]["features"].__setitem__(6, 2),
            lambda m, l: m["cases"][0].update(prompt="secret-data"),
            lambda m, l: m["feature_names"].reverse(),
            lambda m, l: l["labels"].append(l["labels"][0]),
            lambda m, l: l["labels"][0].update(case_id="wrong"),
            lambda m, l: l["labels"][0].update(group_id="wrong"),
            lambda m, l: l["labels"][0].update(model_id="wrong"),
            lambda m, l: l["labels"][0].update(outcome=True),
            lambda m, l: l["labels"][0].update(outcome=.5),
            lambda m, l: l["labels"][0].pop("outcome"),
            lambda m, l: l["labels"][0].update(text="secret-data"),
            lambda m, l: l.update(evidence="external"),
            lambda m, l: l.update(dataset_id="wrong"),
            lambda m, l: l.update(evaluator=""),
            lambda m, l: l.update(label_kind="pairwise"),
        )
        for i, change in enumerate(changes):
            with self.subTest(variant=i):
                self.manifest, self.labels = copy.deepcopy(original)
                change(self.manifest, self.labels)
                with self.assertRaises(ValueError) as error:
                    _, cases = subject.validate_manifest(self.manifest, hashlib.sha256(self.checkpoint_bytes).hexdigest())
                    manifest_hash = hashlib.sha256(json.dumps(self.manifest).encode("utf-8")).hexdigest()
                    self.labels["manifest_sha256"] = manifest_hash
                    subject.validate_labels(self.labels, self.manifest, manifest_hash, cases)
                self.assertNotIn("secret-data", str(error.exception))
        self.manifest, self.labels = copy.deepcopy(original)
        self.manifest["cases"][0]["prompt"] = "secret-data"
        self.assertNotIn("secret-data", self.cli(status=2))

    def test_exact_checkpoint_hash_and_strict_portable_artifact(self):
        original = self.checkpoint_bytes
        self.checkpoint_bytes += b"\n"
        self.assertIn("hash mismatch", self.cli(status=2))
        for change in (lambda c: c.update(format="llmrouter-quality-v1"),
                       lambda c: c.update(shrinkage_k=True),
                       lambda c: c["heads"]["fixture-m"].update(weights=[0]),
                       lambda c: c["heads"]["fixture-m"].update(bias=float("nan"))):
            with self.subTest(change=change):
                self.checkpoint_bytes = original
                self.checkpoint_change(change)
                self.cli(status=2)

    def test_labels_bind_exact_manifest_bytes_and_committed_fixture_hashes(self):
        for manifest_name, labels_name in (("example.manifest.synthetic.json", "example.matched-labels.synthetic.json"),
                                           ("example.shifted-manifest.synthetic.json", "example.shifted-labels.synthetic.json")):
            manifest_bytes = (HERE / manifest_name).read_bytes()
            labels = json.loads((HERE / labels_name).read_bytes())
            self.assertEqual(labels["manifest_sha256"], hashlib.sha256(manifest_bytes).hexdigest())
        manifest_bytes = json.dumps(self.manifest).encode("utf-8")
        self.labels["manifest_sha256"] = hashlib.sha256(manifest_bytes).hexdigest()
        bound = self.cli(bind_fixture_labels=False)
        self.assertEqual(bound["manifest_sha256"], self.labels["manifest_sha256"])
        self.assertIn("label manifest content hash mismatch", self.cli(raw_manifest=manifest_bytes.decode() + "\n", status=2,
                                                                        bind_fixture_labels=False))
        # Same dataset, case, group, model and workload, but a changed feature.
        self.manifest["cases"][0]["features"][-1] = .2
        self.assertIn("label manifest content hash mismatch", self.cli(status=2, bind_fixture_labels=False))
        self.labels.pop("manifest_sha256")
        self.cli(status=2, bind_fixture_labels=False)

    def test_canonical_model_ids_with_slash_and_tag_and_unsafe_shapes(self):
        for model_id in ("example/cloud-large", "ollama/llama3:8b"):
            self.checkpoint_change(lambda obj: obj.update(heads={model_id: next(iter(obj["heads"].values()))}))
            for row in self.manifest["priors"] + self.manifest["cases"] + self.labels["labels"]:
                row["model_id"] = model_id
            output = self.cli()
            self.assertEqual([row["deployed_score"] for row in output["cases"]], [.25] * 4 + [.75] * 4)
            self.assertTrue(all(row["model_id"] == model_id and row["head_present"] for row in output["cases"]))
        spec = importlib.util.spec_from_file_location("quality_audit_test_model_ids", SCRIPT)
        subject = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(subject)
        for model_id in ("https://example.org/model", "https://user:secret@example.org/model", "user:secret@host/model",
                         "provider//model", "/absolute/model", "provider/../model", "provider/./model", "provider/model/",
                         "provider/model?key=secret", "provider/model#secret", "provider/model%2fsecret", "provider\\model",
                         "provider:secret/model", "x" * 129):
            with self.subTest(model_id=model_id):
                self.assertFalse(subject.model_identifier(model_id))
        self.manifest["priors"][0]["model_id"] = "https://user:secret@example.org/model"
        self.assertNotIn("secret", self.cli(status=2))

    def test_input_bounds_and_duplicate_json_keys(self):
        self.assertIn("duplicate JSON field", self.cli(status=2, raw_manifest='{"schema":"bad",' + json.dumps(self.manifest)[1:]))
        self.assertIn("exceeds 1 MiB", self.cli(status=2, raw_manifest=" " * 1_048_577))
