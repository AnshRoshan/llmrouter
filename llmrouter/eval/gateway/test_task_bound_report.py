"""Offline CLI regressions for exact observation/manifest provenance."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BOUND = HERE / "task_bound_report.py"
LEGACY = HERE / "task_report.py"
LABELS = "llmrouter-gateway-task-labels-v2"
REPORT = "llmrouter-gateway-task-report-v2"
MODE = "sha256_exact_bytes_not_authenticated"


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def jsonl(rows):
    return "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode("utf-8")


class TaskArtifactBindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest_raw = (HERE / "example.tasks.synthetic.json").read_bytes()
        self.rows_raw = (HERE / "example.task-observations.synthetic.jsonl").read_bytes()
        self.labels_v1_raw = (HERE / "example.task-labels.synthetic.json").read_bytes()
        self.manifest = self.root / "manifest.json"
        self.observations = self.root / "rows.jsonl"
        self.labels = self.root / "labels.json"

    def run_cli(self, script=BOUND, *, manifest=None, rows=None, labels=None, stdin=False, status=0):
        manifest = self.manifest_raw if manifest is None else manifest
        rows = self.rows_raw if rows is None else rows
        self.manifest.write_bytes(manifest)
        self.observations.write_bytes(rows)
        command = [sys.executable, "-B", str(script), str(self.manifest), "-" if stdin else str(self.observations)]
        if labels is not None:
            self.labels.write_bytes(labels)
            command += ["--labels", str(self.labels)]
        elif script == BOUND:
            command += ["--binding-only"]
        result = subprocess.run(command, input=rows if stdin else None, capture_output=True, timeout=20)
        self.assertEqual(result.returncode, status, result.stderr.decode("utf-8"))
        if status:
            self.assertEqual(result.stdout, b"")
            return result.stderr.decode("utf-8")
        self.assertEqual(result.stderr, b"")
        return json.loads(result.stdout)

    def labels_v2(self, *, manifest=None, rows=None, values=None):
        labels = json.loads(self.labels_v1_raw) if values is None else copy.deepcopy(values)
        return {**labels, "schema": LABELS,
                "manifest_sha256": sha(self.manifest_raw if manifest is None else manifest),
                "observations_sha256": sha(self.rows_raw if rows is None else rows)}

    @staticmethod
    def encoded(doc):
        return (json.dumps(doc, sort_keys=True) + "\n").encode("utf-8")

    def test_descriptor_and_stdin_hash_exact_bytes(self):
        manifest = self.manifest_raw + b" \n"
        rows = self.rows_raw.replace(b"\n", b"\r\n")
        descriptor = self.run_cli(manifest=manifest, rows=rows)
        self.assertEqual(descriptor, {
            "schema": "llmrouter-gateway-task-binding-v1",
            "experiment_id": "whole-task-fixture", "gateway": "example-gateway", "evidence": "synthetic",
            "manifest_sha256": sha(manifest), "observations_sha256": sha(rows), "binding": MODE,
        })
        self.assertEqual(self.run_cli(manifest=manifest, rows=rows, stdin=True), descriptor)
        self.assertNotEqual(descriptor["observations_sha256"], sha(self.rows_raw))

    def test_bound_report_preserves_legacy_semantics_and_pins_three_artifacts(self):
        labels = self.encoded(self.labels_v2())
        report = self.run_cli(labels=labels)
        self.assertEqual(report, self.run_cli(labels=labels, stdin=True))
        self.assertEqual(report["schema"], REPORT)
        self.assertEqual(report["binding"], MODE)
        self.assertEqual(report["manifest_sha256"], sha(self.manifest_raw))
        self.assertEqual(report["observations_sha256"], sha(self.rows_raw))
        self.assertEqual(report["labels_sha256"], sha(labels))
        self.assertEqual(report["arms"]["sidecar"]["cost"]["usd_per_successful_task"], .06)
        self.assertEqual(report["arms"]["sidecar"]["mean_task_score"], .3)
        prior = self.run_cli(LEGACY, labels=self.labels_v1_raw)
        unbound = {k: v for k, v in report.items() if k not in
                   {"binding", "manifest_sha256", "observations_sha256", "labels_sha256"}}
        unbound["schema"] = prior["schema"]
        self.assertEqual(unbound, prior)
        # Do not silently upgrade or downgrade schemas on either CLI.
        self.assertIn("fields or schema", self.run_cli(labels=self.labels_v1_raw, status=2))
        self.assertIn("fields or schema", self.run_cli(LEGACY, labels=labels, status=2))

    def test_stale_same_id_run_cannot_reuse_labels(self):
        rows = [json.loads(line) for line in self.rows_raw.splitlines()]
        # Different synthetic evidence, identical group and request IDs.
        # This is not a test that a transport failure implies a task failure.
        for row in rows:
            if row["request_id"] in {"s-03", "s-04"}:
                row["status"] = "failure"
                row["cost"]["usd"] = .25
        changed = jsonl(rows)
        old_labels = self.encoded(self.labels_v2())
        self.assertNotEqual(sha(changed), sha(self.rows_raw))
        # Reproduce the provenance gap in the old explicitly unbound format.
        old = self.run_cli(LEGACY, rows=changed, labels=self.labels_v1_raw)
        self.assertTrue(old["comparison"]["complete_verdict_cohort"])
        self.assertEqual(old["arms"]["sidecar"]["cost"]["usd_per_successful_task"], .52)
        self.assertEqual(old["arms"]["sidecar"]["mean_task_score"], .3)
        self.assertIn("observations_sha256 content hash mismatch",
                      self.run_cli(rows=changed, labels=old_labels, status=2))
        self.assertEqual(self.run_cli(rows=changed)["observations_sha256"], sha(changed))

    def test_raw_reordering_whitespace_and_manifest_change_require_new_binding(self):
        labels = self.encoded(self.labels_v2())
        for rows in (b"\n".join(reversed(self.rows_raw.splitlines())) + b"\n",
                     self.rows_raw + b"\n", self.rows_raw.replace(b"\n", b"\r\n")):
            with self.subTest(digest=sha(rows)):
                self.assertIn("observations_sha256 content hash mismatch",
                              self.run_cli(rows=rows, labels=labels, status=2))
        self.assertIn("manifest_sha256 content hash mismatch",
                      self.run_cli(manifest=self.manifest_raw + b"\n", labels=labels, status=2))

    def test_correct_digest_does_not_make_missing_cases_or_unknown_cost_complete(self):
        rows = [json.loads(line) for line in self.rows_raw.splitlines()]
        rows = [row for row in rows if row["case_id"] != "turn-02"]
        rows[0].pop("cost")
        changed = jsonl(rows)
        report = self.run_cli(rows=changed, labels=self.encoded(self.labels_v2(rows=changed)))
        self.assertEqual(report["observations_sha256"], sha(changed))
        self.assertFalse(report["comparison"]["complete_request_cohort"])
        self.assertFalse(report["comparison"]["complete_verdict_cohort"])
        self.assertIsNone(report["comparison"]["cost_quality_points"])
        for arm in report["arms"].values():
            self.assertEqual((arm["expected_cases"], arm["observed_cases"], arm["bound_task_verdicts"]),
                             (5, 4, 2))
            self.assertIsNone(arm["cost"]["total_usd"])
            self.assertIsNone(arm["cost"]["usd_per_successful_task"])

    def test_bound_artifact_does_not_pool_mixed_cost_sources(self):
        # Invented rows exercise provenance checks, never actual provider data.
        manifest_doc = json.loads(self.manifest_raw)
        manifest_doc["evidence"] = "actual_provider"
        manifest = self.encoded(manifest_doc)
        rows = [json.loads(line) for line in self.rows_raw.splitlines()]
        for row in rows:
            row["evidence"] = "actual_provider"
            row["cost"]["source"] = "invoice" if row["arm"] == "native_baseline" else "gateway_estimate"
        rows[0]["cost"]["source"] = "gateway_estimate"
        changed = jsonl(rows)
        labels = json.loads(self.labels_v1_raw)
        labels.update(evidence="actual_provider", source="external")
        report = self.run_cli(manifest=manifest, rows=changed,
                              labels=self.encoded(self.labels_v2(manifest=manifest, rows=changed, values=labels)))
        self.assertTrue(report["comparison"]["complete_verdict_cohort"])
        self.assertIsNone(report["comparison"]["comparable_cost_source"])
        self.assertIsNone(report["comparison"]["cost_quality_points"])
        self.assertIsNone(report["arms"]["native_baseline"]["cost"]["total_usd"])

    def test_hash_fields_and_existing_label_validation_fail_closed(self):
        for field in ("manifest_sha256", "observations_sha256"):
            for value in (None, True, 123, "0" * 63, "g" * 64, "A" * 64):
                with self.subTest(field=field, value=value):
                    label = self.labels_v2()
                    label[field] = value
                    self.assertIn(f"invalid {field}", self.run_cli(labels=self.encoded(label), status=2))
            label = self.labels_v2()
            del label[field]
            self.assertIn("fields or schema", self.run_cli(labels=self.encoded(label), status=2))
            label = self.labels_v2()
            label[field] = "0" * 64
            self.assertIn(f"{field} content hash mismatch", self.run_cli(labels=self.encoded(label), status=2))
        label = self.labels_v2()
        label["labels"][0]["request_ids"].reverse()
        self.assertIn("label request ID", self.run_cli(labels=self.encoded(label), status=2))
        label = self.labels_v2()
        label["experiment_id"] = "other-experiment"
        self.assertIn("outside declared cohort", self.run_cli(labels=self.encoded(label), status=2))
        label = self.labels_v2()
        label["extra"] = "not-supported"
        self.assertIn("fields or schema", self.run_cli(labels=self.encoded(label), status=2))
        literal = self.encoded(self.labels_v2())
        # Decoded duplicate names, including differently escaped spellings.
        duplicate = b'{"manifest_\\u0073ha256":"' + b"0" * 64 + b'",' + literal[1:]
        self.assertIn("duplicate JSON field", self.run_cli(labels=duplicate, status=2))

    def test_bound_mode_reuses_strict_observation_parser_and_size_limits(self):
        first = self.rows_raw.splitlines(keepends=True)[0]
        duplicate = b'{"\\u0061rm":"sidecar",' + first[1:] + self.rows_raw[len(first):]
        self.assertIn("duplicate JSON field", self.run_cli(rows=duplicate, status=2))
        self.assertIn("duplicate case or request", self.run_cli(rows=self.rows_raw + first, status=2))
        self.assertIn("manifest must be a JSON object", self.run_cli(manifest=b"[]", status=2))
        self.assertIn("labels must be a JSON object", self.run_cli(labels=b"null", status=2))
        self.assertIn("manifest exceeds input size limit", self.run_cli(manifest=b" " * (1_048_576 + 1), status=2))
        self.assertIn("observations exceeds input size limit", self.run_cli(rows=b" " * (8 * 1_048_576 + 1), status=2))
        self.assertIn("labels exceeds input size limit", self.run_cli(labels=b" " * (1_048_576 + 1), status=2))


if __name__ == "__main__":
    unittest.main()
