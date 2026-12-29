"""Independent, synthetic receipt count and boundary tests."""
from __future__ import annotations

import copy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import receipt_coverage as subject

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "example.v2-host.synthetic.json"
TRACE = HERE / "example.v2-trace.synthetic.jsonl"
COMMAND = [sys.executable, "-B", str(HERE / "receipt_coverage.py")]


class ReceiptCoverageTest(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(MANIFEST.read_text())
        self.trace = [json.loads(line) for line in TRACE.read_text().splitlines()]

    def summarize(self, manifest=None, rows=None):
        return subject.summarize(self.manifest if manifest is None else manifest,
                                 [json.dumps(r) for r in (self.trace if rows is None else rows)])

    def test_exact_independent_fixture_ledger(self):
        result = self.summarize()
        self.assertEqual(result["manifest_requests"], 6)
        self.assertFalse(result["all_manifest_requests_resolved"])
        self.assertIsNone(result["complete_attempt_receipt_coverage"])
        self.assertEqual(result["duplicate_trace_rows_ignored"], 2)
        arm = result["by_arm"]["sidecar"]
        self.assertEqual(arm, {
            "manifest_requests": 6,
            "delivery": {"resolved_success": 2, "resolved_failure": 1,
                         "resolved_cancelled": 1, "missing_final": 1,
                         "missing_served_attempt": 1},
            "requests_by_observed_attempt_receipts": {
                "none_observed": 2, "one_observed": 3, "multiple_observed": 1},
            "observed_attempt_receipts": {
                "total": 6,
                "by_outcome": {"succeeded": 5, "failed": 1, "cancelled": 0},
                "by_plan_pair_relation": {"same_pair": 5,
                                          "same_model_different_backend": 0,
                                          "different_model": 1},
                "with_usage_counters": 5, "with_latency_ms": 6,
            },
            "successful_receipt_delivery_role": {
                "resolved_served_winner": 2, "nonwinner_of_resolved_success": 1,
                "resolved_failed_or_cancelled_delivery": 1, "delivery_unresolved": 1},
        })
        self.assertEqual(result["by_arm"]["native_baseline"]["manifest_requests"], 0)

    def test_missing_retained_attempts_not_assumed_complete(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["requests"] = [manifest["requests"][0]]
        rows = [r for r in self.trace if r.get("request_id") == "r1"
                and r.get("event_id") not in ("e1", "e2")]
        result = self.summarize(manifest, rows)
        arm = result["by_arm"]["sidecar"]
        self.assertTrue(result["all_manifest_requests_resolved"])
        self.assertIsNone(result["complete_attempt_receipt_coverage"])
        self.assertEqual(arm["observed_attempt_receipts"]["total"], 1)
        self.assertEqual(arm["requests_by_observed_attempt_receipts"]["one_observed"], 1)
        self.assertEqual(arm["successful_receipt_delivery_role"]["resolved_served_winner"], 1)
        # If the actual winner is missing but a hedge is retained, that hedge
        # never becomes a known served or nonwinner-of-resolved-success result.
        rows = [r for r in self.trace if r.get("request_id") == "r1"
                and r.get("event_id") != "e3"]
        incomplete = self.summarize(manifest, rows)
        arm = incomplete["by_arm"]["sidecar"]
        self.assertEqual(arm["delivery"]["missing_served_attempt"], 1)
        self.assertEqual(arm["successful_receipt_delivery_role"]["delivery_unresolved"], 1)
        self.assertEqual(arm["successful_receipt_delivery_role"]["resolved_served_winner"], 0)

    def test_empty_trace_keeps_declared_denominator(self):
        result = self.summarize(rows=[])
        arm = result["by_arm"]["sidecar"]
        self.assertEqual(arm["delivery"]["missing_final"], 6)
        self.assertEqual(arm["requests_by_observed_attempt_receipts"]["none_observed"], 6)
        self.assertEqual(arm["observed_attempt_receipts"]["total"], 0)
        self.assertIsNone(result["complete_attempt_receipt_coverage"])

    def test_order_replay_and_privacy(self):
        normal = self.summarize()
        manifest = copy.deepcopy(self.manifest)
        manifest["experiment_id"] = "PRIVATE_EXPERIMENT_FIXTURE"
        manifest["gateway"] = "PRIVATE_GATEWAY_FIXTURE"
        for request in manifest["requests"]:
            request["session_id"] = "PRIVATE_SESSION_FIXTURE"
        rows = copy.deepcopy(list(reversed(self.trace)))
        rows.append({"event": "outcome", "request_id": "PRIVATE_UNRELATED_FIXTURE",
                     "text": "PRIVATE_PROMPT_FIXTURE"})
        for row in rows:
            row["private_extra"] = "PRIVATE_KEY_FIXTURE"
        self.assertEqual(self.summarize(manifest, rows), normal)
        rows.append(copy.deepcopy(self.trace[1]))
        replay = self.summarize(manifest, rows)
        self.assertEqual(replay["by_arm"], normal["by_arm"])
        self.assertEqual(replay["duplicate_trace_rows_ignored"], 3)
        self.assertNotIn("PRIVATE_", json.dumps(replay))

    def test_same_model_different_backend_and_cancelled_receipt(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["routes"][1]["model_id"] = "primary"
        # Keep another arm separate and cancellation count independently known.
        manifest["requests"][1]["arm"] = "native_baseline"
        rows = copy.deepcopy(self.trace)
        for row in rows:
            if row.get("actual", {}).get("model_id") == "alternate":
                row["actual"]["model_id"] = "primary"
            if row.get("event_id") == "e1":
                row["outcome"] = "cancelled"
        result = self.summarize(manifest, rows)
        sidecar = result["by_arm"]["sidecar"]
        baseline = result["by_arm"]["native_baseline"]
        self.assertEqual(sidecar["observed_attempt_receipts"]["by_plan_pair_relation"],
                         {"same_pair": 4, "same_model_different_backend": 1, "different_model": 0})
        self.assertEqual(sidecar["observed_attempt_receipts"]["by_outcome"],
                         {"succeeded": 4, "failed": 0, "cancelled": 1})
        self.assertEqual(baseline["delivery"]["resolved_failure"], 1)
        self.assertEqual(baseline["successful_receipt_delivery_role"]
                         ["resolved_failed_or_cancelled_delivery"], 1)

    def test_multiple_decisions_zero_latency_and_missing_measurements(self):
        rows = copy.deepcopy(self.trace)
        for row in rows:
            if row.get("event_id") == "e7":
                row["latency_ms"] = 0  # known zero still counts
                row.pop("usage")
        for row in rows:
            if row.get("event_id") == "e1":
                row.pop("latency_ms")  # no measurement, not a zero
        prior = {**rows[2], "decision_id": "earlier-decision", "event_id": "earlier-event"}
        result = self.summarize(rows=[*rows, prior])
        arm = result["by_arm"]["sidecar"]
        self.assertEqual(arm["observed_attempt_receipts"]["total"], 7)
        self.assertEqual(arm["observed_attempt_receipts"]["with_latency_ms"], 6)
        self.assertEqual(arm["observed_attempt_receipts"]["with_usage_counters"], 5)
        self.assertEqual(arm["successful_receipt_delivery_role"]["nonwinner_of_resolved_success"], 2)
        self.assertEqual(arm["successful_receipt_delivery_role"]["resolved_served_winner"], 2)
        self.assertIsNone(result["complete_attempt_receipt_coverage"])

    def test_conflicts_and_authoritative_mode_fail(self):
        changed = copy.deepcopy(self.trace[1])
        changed["outcome"] = "cancelled"
        with self.assertRaises(ValueError):
            self.summarize(rows=[*self.trace, changed])
        for event in ("outcome", "outcome_final"):
            rows = [copy.deepcopy(r) for r in self.trace
                    if r.get("request_id") == "r6" and r.get("event") != "outcome_plan"]
            for row in rows:
                if row.get("event") == event:
                    row["mode"] = "authoritative_affinity_v2"
            with self.subTest(event=event), self.assertRaisesRegex(ValueError, "mode"):
                self.summarize(rows=rows)

    def test_bounded_inputs(self):
        with patch.object(subject, "MAX_MANIFEST_BYTES", 8):
            with self.assertRaises(ValueError):
                subject.read_manifest(io.BytesIO(b"x" * 9))
        with patch.object(subject, "MAX_LINE_BYTES", 5):
            with self.assertRaises(ValueError):
                subject.read_traces([io.BytesIO(b"x" * 6)])
        with patch.object(subject, "MAX_TRACE_BYTES", 5):
            with self.assertRaises(ValueError):
                subject.read_traces([io.BytesIO(b"xx\n"), io.BytesIO(b"xx\n")])
        with patch.object(subject, "MAX_LINES", 2):
            with self.assertRaises(ValueError):
                subject.read_traces([io.BytesIO(b"\n\n\n")])
        with self.assertRaises(UnicodeError):
            subject.read_traces([io.BytesIO(b"\xff")])

    def test_actual_cli_incomplete_and_rejection_without_input_values(self):
        p = subprocess.run([*COMMAND, str(MANIFEST), str(TRACE)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertEqual(json.loads(p.stdout), self.summarize())
        p = subprocess.run([*COMMAND, str(MANIFEST), "-"],
                           input='{"event":"outcome","request_id":"SECRET_MARKER","request_id":"r1"}',
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stdout, "")
        self.assertNotIn("SECRET_MARKER", p.stderr)
        p = subprocess.run([*COMMAND, str(MANIFEST), "-", "-"],
                           input="", capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (1, ""))
        p = subprocess.run([*COMMAND, str(MANIFEST), *([str(TRACE)] * 65)],
                           capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (1, ""))

    def test_actual_cli_resolved_success_does_not_claim_attempt_coverage(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["requests"] = [manifest["requests"][-1]]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "host.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            p = subprocess.run([*COMMAND, str(path), "-"], input=TRACE.read_text(),
                               capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        result = json.loads(p.stdout)
        self.assertTrue(result["all_manifest_requests_resolved"])
        self.assertIsNone(result["complete_attempt_receipt_coverage"])
        self.assertEqual(result["by_arm"]["sidecar"]["observed_attempt_receipts"]["total"], 1)
        self.assertEqual(result["duplicate_trace_rows_ignored"], 1)


if __name__ == "__main__":
    unittest.main()
