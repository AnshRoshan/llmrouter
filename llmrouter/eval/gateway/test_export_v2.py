"""Offline fixture/contract coverage for accepted v2 outcome trace export."""
from __future__ import annotations

import copy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import export_v2 as subject
import report

HERE = Path(__file__).resolve().parent


class V2ExportTest(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((HERE / "example.v2-host.synthetic.json").read_text())
        self.trace = [json.loads(line) for line in
                      (HERE / "example.v2-trace.synthetic.jsonl").read_text().splitlines()]

    def run_export(self, manifest=None, traces=None):
        return subject.export(self.manifest if manifest is None else manifest,
                              (json.dumps(r) for r in (self.trace if traces is None else traces)))

    def test_full_fixture_uses_exact_winner_and_logs_missing_denominator(self):
        rows, coverage = self.run_export()
        self.assertEqual([r["request_id"] for r in rows], ["r1", "r2", "r3", "r6"])
        winner, failed, cancelled, one_shot = rows
        self.assertEqual(winner["selected_route"]["backend"], "node-a")
        self.assertEqual(winner["served_route"]["backend"], "node-b")
        self.assertEqual(winner["usage"], {
            "source": "fixture", "input_tokens": 2000, "output_tokens": 100,
            "cache_read_tokens": 8000, "cache_write_tokens": 0, "cache_miss_tokens": 2000})
        self.assertEqual(winner["cost"], {"source": "fixture", "usd": .013})
        self.assertEqual(winner["latency_ms"], 200)  # host wall time, not 110ms attempt
        self.assertEqual(winner["quality"], [{"metric": "fixture-rubric-v1", "score": 1}])
        self.assertEqual(failed["status"], "failure")
        self.assertEqual(failed["cost"]["usd"], .006)
        self.assertEqual(cancelled["status"], "cancelled")
        for row in (failed, cancelled):
            self.assertNotIn("served_route", row)
            self.assertNotIn("usage", row)
        self.assertNotIn("cost", cancelled)
        self.assertEqual(one_shot["status"], "success")
        self.assertEqual(one_shot["usage"]["input_tokens"], 50)
        self.assertNotIn("cost", one_shot)
        self.assertNotIn("quality", one_shot)
        self.assertNotIn("fallback", one_shot)
        self.assertEqual(coverage["manifest_requests"], 6)
        self.assertEqual(coverage["exported_requests"], 4)
        self.assertEqual(coverage["unresolved_requests"], 2)
        self.assertFalse(coverage["complete"])
        self.assertEqual(coverage["duplicate_trace_rows_ignored"], 2)
        self.assertEqual(coverage["by_arm"]["sidecar"]["unresolved"], 2)
        self.assertEqual({r["request_id"]: r["reason"] for r in coverage["unresolved"]},
                         {"r4": "missing_final", "r5": "missing_served_attempt"})
        # The unchanged scorecard consumes these rows as JSONL, not the
        # separate coverage artifact. Unpriced failures never become zero.
        [group] = report.report(report.read_jsonl(json.dumps(r) for r in rows))["groups"]
        arm = group["arms"]["sidecar"]
        self.assertEqual(arm["requests"], 4)
        self.assertEqual(arm["status"], {"success": 2, "failure": 1, "cancelled": 1})
        usage = arm["usage"]["by_source"]["fixture"]
        self.assertEqual(usage["total_input_tokens"]["observed_total"], 10_050)
        self.assertEqual(usage["cache_read_tokens"]["observed_total"], 8000)
        self.assertIsNone(arm["cost"]["by_source"]["fixture"]["usd_per_successful_request"])

    def test_trace_order_and_unrelated_rows_do_not_select_hedge(self):
        # Log rotation/overlap can change arrival order; no first/last-success
        # inference. Unrelated events/metadata cannot leak into scorecard rows.
        traces = list(reversed(self.trace))
        traces.append({"schema": "llmrouter-trace-v1", "event": "decision",
                       "text": "SENSITIVE_FIXTURE_DO_NOT_EXPORT"})
        traces.append({"schema": "llmrouter-trace-v1", "event": "outcome_plan",
                       "request_id": "other-request", "text": "SENSITIVE_DO_NOT_EXPORT"})
        for row in traces:
            if row.get("request_id") == "r1":
                row["unrecognized_metadata"] = "SECRET_TRACE_FIXTURE"
                row["cost"] = {"source": "invoice", "usd": 9999}
                row["quality"] = [{"metric": "untrusted", "score": 0}]
        rows, cov = self.run_export(traces=traces)
        self.assertEqual(rows[0]["served_route"]["backend"], "node-b")
        self.assertEqual(rows[0]["cost"]["usd"], .013)
        self.assertEqual(rows[0]["quality"][0]["metric"], "fixture-rubric-v1")
        self.assertNotIn("SECRET_TRACE", json.dumps((rows, cov)))
        self.assertNotIn("SENSITIVE", json.dumps((rows, cov)))

    def test_exact_final_pair_attempt_and_decision_corruption_rejected(self):
        for field, value in (
            ("actual", {"model_id": "primary", "backend_id": "node-a"}),
            ("served_attempt_id", "try2"),
            ("decision_id", "different-decision"),
            ("served_attempt_event_id", "e2"),  # different accepted successful hedge
        ):
            with self.subTest(field=field):
                traces = copy.deepcopy(self.trace)
                for row in traces:
                    if row.get("event") == "outcome_final" and row.get("request_id") == "r1":
                        row[field] = value
                with self.assertRaises(ValueError):
                    self.run_export(traces=traces)
        # A final cannot name a recorded failed attempt, even if its pair and
        # IDs otherwise match, and cannot name any winner on failed delivery.
        traces = copy.deepcopy(self.trace)
        for row in traces:
            if row.get("event") == "outcome_final" and row.get("request_id") == "r1":
                row.update(served_attempt_id="try1", served_attempt_event_id="e1",
                           actual={"model_id": "primary", "backend_id": "node-a"})
        with self.assertRaises(ValueError):
            self.run_export(traces=traces)
        traces = copy.deepcopy(self.trace)
        final = next(r for r in traces if r.get("event") == "outcome_final" and r["request_id"] == "r2")
        final["served_attempt_id"] = "try4"
        with self.assertRaises(ValueError):
            self.run_export(traces=traces)

    def test_duplicate_semantic_receipts_replay_but_conflicts_reject(self):
        attempts = [r for r in self.trace if r["event"] == "outcome"]
        final = next(r for r in self.trace if r["event"] == "outcome_final")
        for conflict in (
            {**attempts[0], "outcome": "cancelled"},  # event ID payload changed
            {**attempts[0], "event_id": "new-event"},  # duplicate attempt ID
            {**attempts[0], "request_id": "r3", "decision_id": "d3"},  # event ID reused
            {**final, "final_event_id": "new-final"},  # multiple terminal receipts
            {**final, "request_id": "r3", "decision_id": "d3"},  # reused final ID
            {**self.trace[0], "request_id": "r2"},  # decision ownership conflict
        ):
            with self.subTest(conflict=conflict.get("event")):
                with self.assertRaises(ValueError):
                    self.run_export(traces=[*self.trace, conflict])
        # Exact copy with different timestamp reflects overlapping exports.
        rows, cov = self.run_export(traces=[*self.trace, {**final, "ts": "rotated-copy"}])
        self.assertEqual(len(rows), 4)
        self.assertEqual(cov["duplicate_trace_rows_ignored"], 3)

    def test_multiple_decisions_only_exact_final_and_no_ambiguous_primary(self):
        alternate = {"model_id": "alternate", "backend_id": "node-b"}
        extra = {**self.trace[0], "decision_id": "prior-plan", "planned": alternate}
        rows, coverage = self.run_export(traces=[extra, *self.trace])
        self.assertEqual(rows[0]["served_route"]["backend"], "node-b")
        self.assertNotIn("selected_route", rows[0])
        self.assertEqual(coverage["by_arm"]["sidecar"]["missing_selected_route"], 1)
        # Losing a plan row doesn't make a verified final/winner nonexistent,
        # but the exporter cannot report the requested primary route.
        traces = [r for r in self.trace if not (r["request_id"] == "r6" and r["event"] == "outcome_plan")]
        rows, coverage = self.run_export(traces=traces)
        self.assertEqual(rows[-1]["served_route"]["backend"], "node-a")
        self.assertNotIn("selected_route", rows[-1])
        self.assertEqual(coverage["by_arm"]["sidecar"]["missing_selected_route"], 1)

    def test_explicit_host_usage_provenance_and_missing_winner_usage(self):
        # Trace shape alone cannot authenticate actual provider usage sources,
        # cost or quality. A valid final without provenance still exports route.
        manifest = copy.deepcopy(self.manifest)
        manifest["evidence"] = "actual_provider"
        for host in manifest["requests"]:
            for key in ("usage_source", "cost", "quality"):
                host.pop(key, None)
        rows, coverage = self.run_export(manifest)
        self.assertEqual(rows[0]["status"], "success")
        self.assertEqual(rows[0]["served_route"]["backend"], "node-b")
        self.assertNotIn("usage", rows[0])
        self.assertNotIn("cost", rows[0])
        self.assertEqual(coverage["by_arm"]["sidecar"]["success_missing_usage"], 2)
        manifest["requests"][0]["usage_source"] = "provider_reported"
        rows, cov = self.run_export(manifest)
        self.assertEqual(rows[0]["usage"]["source"], "provider_reported")
        self.assertEqual(cov["by_arm"]["sidecar"]["success_missing_usage"], 1)
        manifest["requests"][0]["usage_source"] = "fixture"
        with self.assertRaises(ValueError):
            self.run_export(manifest)
        traces = copy.deepcopy(self.trace)
        for row in traces:
            if row.get("event_id") == "e7":
                row.pop("usage")
        rows, cov = self.run_export(traces=traces)
        self.assertNotIn("usage", rows[-1])
        self.assertEqual(cov["by_arm"]["sidecar"]["success_missing_usage"], 1)

    def test_litellm_one_shot_delivery_receipt_shape_and_actual_counts(self):
        # Mirrors the #63 verified SDK normalized response contract: an
        # independently identified deployment, explicit inclusive prompt
        # 10k / 8k cached tokens normalized *before* trace, no separate writes.
        # This is a fixture, not a claim to have fetched a live provider bill.
        manifest = copy.deepcopy(self.manifest)
        manifest["gateway"] = "litellm-1.115.1-fixture"
        manifest["requests"] = [manifest["requests"][-1]]
        traces = [copy.deepcopy(r) for r in self.trace if r["request_id"] == "r6"]
        for row in traces:
            if row["event"] == "outcome":
                row["usage"] = {"input_tokens": 2000, "output_tokens": 100,
                                "cache_read_tokens": 8000, "cache_write_tokens": 0}
        rows, cov = self.run_export(manifest, traces)
        self.assertTrue(cov["complete"])
        self.assertEqual(len(rows), 1)
        actual = report.validate(rows[0])["usage"]
        self.assertEqual(actual["total_input_tokens"], 10_000)
        self.assertEqual(actual["cache_read_tokens"], 8000)
        self.assertEqual(actual["cache_write_tokens"], 0)
        self.assertNotIn("cache_write_1h_tokens", actual)  # unknown is not observed zero

    def test_manifest_strictness_and_host_status_agreement(self):
        for change in (
            {"status": "failure"}, {"response_cache_hit": True}, {"request_id": "r2"},
            {"request_id": "raw prompt value"}, {"no_raw_prompt": "SECRET"},
            {"cost": {"source": "fixture", "usd": 0, "raw_header": "SECRET"}},
        ):
            manifest = copy.deepcopy(self.manifest)
            manifest["requests"][0].update(change)
            with self.subTest(change=list(change)):
                with self.assertRaises(ValueError):
                    self.run_export(manifest)
        manifest = copy.deepcopy(self.manifest)
        manifest["routes"].append(copy.deepcopy(manifest["routes"][0]))
        with self.assertRaises(ValueError):
            self.run_export(manifest)
        manifest = copy.deepcopy(self.manifest)
        manifest["routes"][0]["provider"] = "user:secret@example.com"
        with self.assertRaises(ValueError):
            self.run_export(manifest)
        # Omitted final is unresolved even when a host assertion exists.
        manifest = copy.deepcopy(self.manifest)
        manifest["requests"] = [manifest["requests"][3]]
        rows, cov = self.run_export(manifest)
        self.assertEqual(rows, [])
        self.assertEqual(cov["unresolved_requests"], 1)
        self.assertFalse(cov["complete"])

    def test_invalid_usage_and_duplicate_json_keys_fail_without_raw_text(self):
        for usage in (
            {"input_tokens": 2000},  # partial FeedbackUsage is not valid trace usage
            {"input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0,
             "cache_write_tokens": 0, "cache_write_1h_tokens": 1},
            {"input_tokens": True, "output_tokens": 1, "cache_read_tokens": 0,
             "cache_write_tokens": 0},
        ):
            traces = copy.deepcopy(self.trace)
            traces[3]["usage"] = usage
            with self.assertRaises(ValueError):
                self.run_export(traces=traces)
        with self.assertRaisesRegex(ValueError, "invalid or ambiguous JSON"):
            subject.export(self.manifest, ['{"event":"outcome","request_id":"secret",' +
                                           '"request_id":"r1"}'])
        with self.assertRaisesRegex(ValueError, "invalid or ambiguous JSON"):
            subject._loads('{"schema":"secret","schema":"secret"}')
        with self.assertRaisesRegex(ValueError, "invalid or ambiguous JSON"):
            subject._loads('{"number":1e999}')
        traces = copy.deepcopy(self.trace)
        traces[1]["learning_applied"] = True
        with self.assertRaisesRegex(ValueError, "stateless outcome"):
            self.run_export(traces=traces)

    def test_cli_partial_coverage_and_successful_exit(self):
        cmd = [sys.executable, "-B", str(HERE / "export_v2.py")]
        manifest_path = HERE / "example.v2-host.synthetic.json"
        trace_path = HERE / "example.v2-trace.synthetic.jsonl"
        with tempfile.TemporaryDirectory() as tmp:
            coverage = Path(tmp) / "coverage.json"
            result = subprocess.run([*cmd, str(manifest_path), str(trace_path),
                                     "--coverage", str(coverage)], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(len(list(report.read_jsonl(result.stdout.splitlines()))), 4)
            self.assertEqual(json.loads(coverage.read_text())["unresolved_requests"], 2)
            # Never overwrite a file from a prior run.
            prior = coverage.read_text()
            again = subprocess.run([*cmd, str(manifest_path), str(trace_path),
                                    "--coverage", str(coverage)], capture_output=True, text=True)
            self.assertEqual(again.returncode, 1)
            self.assertEqual(again.stdout, "")
            self.assertEqual(coverage.read_text(), prior)
            manifest = copy.deepcopy(self.manifest)
            manifest["requests"] = [manifest["requests"][-1]]
            path = Path(tmp) / "complete.json"
            path.write_text(json.dumps(manifest))
            result = subprocess.run([*cmd, str(path), "-"],
                                     input="\n".join(json.dumps(r) for r in self.trace),
                                     capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(list(report.read_jsonl(io.StringIO(result.stdout)))), 1)
            self.assertTrue(json.loads(result.stderr)["complete"])


if __name__ == "__main__":
    unittest.main()
