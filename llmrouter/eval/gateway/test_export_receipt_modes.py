"""Offline mode-boundary regressions using real authoritative trace writers."""
from __future__ import annotations

import copy
import gzip
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest

import export_v2
import tier_calibration

HERE = Path(__file__).resolve().parent
# The existing decision-only package is dependency-free; no provider/client,
# local port, or optional SDK is needed to exercise its actual handler methods.
sys.path.insert(0, str(HERE.parents[1] / "src"))
from llmrouter import Router
from llmrouter.affinity_outcomes import AffinityOutcomeCoordinator
from llmrouter.canonical_identity import IdentityConfig
from llmrouter.serve import _Handler, _OUTCOME_SCOPE, _parse_affinity_request, _parse_request
from llmrouter.outcomes import OutcomeLedger
from llmrouter.trace import TraceSink

PAIR = {"model_id": "claude-sonnet-class", "backend_id": "anthropic"}
GROUP = {"experiment_id": "mode-fixture", "gateway": "synthetic-gateway", "evidence": "synthetic"}


class LocalHandler:
    """Response stand-in only; no HTTP listener, socket or authentication claim."""

    def __init__(self, router, authoritative):
        self.server = SimpleNamespace(
            router=router, lock=threading.RLock(),
            affinity_coordinator=AffinityOutcomeCoordinator(_OUTCOME_SCOPE) if authoritative else None,
            outcome_ledger=None if authoritative else OutcomeLedger(),
        )

    def _send(self, status, result, **_headers):
        return status, result


class StatelessReceiptModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def write_json(self, path, value):
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def run_cli(self, script, *files):
        return subprocess.run([sys.executable, "-B", str(HERE / script), *(str(f) for f in files)],
                              capture_output=True, text=True, timeout=30)

    def capture(self, outcome, *, authoritative=True):
        """Actual handler/ledger trace; gzip rotation separates the plan."""
        tag = outcome if authoritative else "stateless-" + outcome
        path = self.folder / f"{tag}.jsonl"
        sink = TraceSink(str(path), max_bytes=1024, max_files=1)
        self.addCleanup(sink.close)
        # This harmless synthetic non-outcome row stays just below the rotation
        # threshold, so the plan occupies the first segment and the next
        # actual receipt rotates it away from the active tail.
        sink.write("fixture_padding", {"padding": "x" * 800})
        self.assertLess(path.stat().st_size, 1024)
        router = Router.pure(
            identity=IdentityConfig("canonical-v2", "receipt-mode-fixture"), trace=sink)
        owner = LocalHandler(router, authoritative)
        plan_payload = {
            "request_id": "r1", "session_ref": "a" * 64,
            "workload": "chat", "expected_gap_s": 240, "expected_turns": 8,
            "messages": [{"role": "system", "content": "s" * 8000},
                         {"role": "user", "content": "synthetic turn"}],
            "constraints": {"allowed_pairs": [PAIR]},
        }
        if not authoritative:
            plan_payload.pop("session_ref")
        issue = _Handler._decide_affinity if authoritative else _Handler._decide_v2
        record = _Handler._feedback_affinity if authoritative else _Handler._feedback_v2
        finalize = _Handler._final_affinity if authoritative else _Handler._feedback_final_v2
        status, plan = issue(owner, plan_payload)
        self.assertEqual(status, 200, plan)
        self.assertIs(plan["session_learning"], authoritative)
        self.assertGreaterEqual(path.stat().st_size, 1024)
        decision_id = plan["decision_id"]
        final = {"request_id": "r1", "decision_id": decision_id, "final_event_id": "f1",
                 "outcome": outcome}
        if outcome == "succeeded":
            status, attempt = record(owner, {
                "request_id": "r1", "decision_id": decision_id, "event_id": "e1",
                "attempt_id": "a1", "actual": PAIR, "outcome": "succeeded",
                # Deliberately no cache usage: the valid final records a
                # logical turn but does not apply cache learning.
            })
            self.assertEqual(status, 200, attempt)
            final["served_attempt_id"] = "a1"
        status, accepted = finalize(owner, final)
        self.assertEqual(status, 200, accepted)
        self.assertFalse(accepted["learning_applied"])
        if authoritative:
            self.assertEqual(accepted["turn_recorded"], outcome == "succeeded")
            if outcome == "succeeded":
                self.assertEqual(accepted["learning_status"], "missing_usage")
        else:
            self.assertNotIn("turn_recorded", accepted)
        sink.close()

        archived = self.folder / f"{tag}.1.jsonl.gz"
        with gzip.open(archived, "rt", encoding="utf-8") as stream:
            old_lines = stream.readlines()
        tail_lines = path.read_text(encoding="utf-8").splitlines()
        old_rows = [json.loads(line) for line in old_lines]
        tail_rows = [json.loads(line) for line in tail_lines]
        self.assertEqual([r["event"] for r in old_rows], ["fixture_padding", "outcome_plan"])
        self.assertEqual([r["event"] for r in tail_rows],
                         ["outcome", "outcome_final"] if outcome == "succeeded" else ["outcome_final"])
        self.assertTrue(all(r["learning_applied"] is False for r in tail_rows))
        if authoritative:
            self.assertTrue(all(r["mode"] == "authoritative_affinity_v2" for r in tail_rows))
        else:
            self.assertTrue(all("mode" not in r for r in [*old_rows[1:], *tail_rows]))
        full = self.folder / f"{tag}-full.jsonl"
        full.write_text("".join(old_lines) + "\n".join(tail_lines) + "\n", encoding="utf-8")
        host = {"schema": export_v2.MANIFEST_SCHEMA, **GROUP,
                "routes": [{**PAIR, "provider": "fixture"}],
                "requests": [{"request_id": "r1", "case_id": "case-1", "arm": "sidecar",
                              "status": {"succeeded": "success", "failed": "failure",
                                         "cancelled": "cancelled"}[outcome]}]}
        host_path = self.write_json(self.folder / f"{tag}-host.json", host)
        # For the tier downstream test, derive recommendation and estimated
        # segment size from the actual request and decision rather than invent
        # a mismatch: this is synthetic recommendation evidence, not usage.
        parse = _parse_affinity_request if authoritative else _parse_request
        req, _, _ = parse(plan_payload, router)
        segments = router.engine.segment_tokens(req, router.engine.estimate_prefix_tokens(req))
        decision_manifest = {"schema": tier_calibration.MANIFEST_SCHEMA, **GROUP,
                             "decisions": [{"request_id": "r1", "decision_id": decision_id,
                                            "recommended": PAIR,
                                            "segments": [{"segment": k.value,
                                                          "estimated_tokens": n,
                                                          "ttl": plan["ttl_by_segment"][k.value]}
                                                         for k, n in segments.items()
                                                         if k.value in plan["ttl_by_segment"]]}]}
        self.assertTrue(decision_manifest["decisions"][0]["segments"])
        decision_path = self.write_json(self.folder / f"{tag}-tier.json", decision_manifest)
        return host_path, path, full, decision_path

    def reject_cli(self, script, *files):
        result = self.run_cli(script, *files)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("synthetic-gateway", result.stderr)
        return result

    def test_actual_authoritative_success_rotation_tail_refuses_export_and_tier(self):
        host, tail, full, decision = self.capture("succeeded")
        for source in (full, tail):
            with self.subTest(source=source.name):
                coverage = self.folder / (source.stem + "-coverage.json")
                result = self.reject_cli("export_v2.py", host, source, "--coverage", coverage)
                self.assertIn("unsupported receipt mode", result.stderr)
                self.assertFalse(coverage.exists())
                result = self.reject_cli("tier_calibration.py", host, decision, source)
                self.assertIn("unsupported receipt mode", result.stderr)
                self.reject_cli("receipt_coverage.py", host, source)

    def test_actual_failed_and_cancelled_final_only_tails_refuse(self):
        for outcome in ("failed", "cancelled"):
            with self.subTest(outcome=outcome):
                host, tail, _, _ = self.capture(outcome)
                result = self.reject_cli("export_v2.py", host, tail)
                self.assertIn("unsupported receipt mode", result.stderr)
                self.reject_cli("receipt_coverage.py", host, tail)

    def test_actual_unmarked_stateless_full_tail_and_missing_winner_controls(self):
        host, tail, full, decision = self.capture("succeeded", authoritative=False)
        for source, has_plan in ((full, True), (tail, False)):
            with self.subTest(has_plan=has_plan):
                result = self.run_cli("export_v2.py", host, source)
                self.assertEqual(result.returncode, 0, result.stderr)
                row, coverage = json.loads(result.stdout), json.loads(result.stderr)
                self.assertEqual(row["status"], "success")
                self.assertEqual(row["served_route"]["model"], PAIR["model_id"])
                self.assertEqual("selected_route" in row, has_plan)
                self.assertTrue(coverage["complete"])
                self.assertEqual(coverage["by_arm"]["sidecar"]["missing_selected_route"], int(not has_plan))
                self.assertNotIn("usage", row)
                tier = self.run_cli("tier_calibration.py", host, decision, source)
                self.assertEqual(tier.returncode, 0, tier.stderr)
                self.assertEqual(json.loads(tier.stdout)["matched_requests"], 1)
                audit = self.run_cli("receipt_coverage.py", host, source)
                self.assertEqual(audit.returncode, 0, audit.stderr)
                self.assertIsNone(json.loads(audit.stdout)["complete_attempt_receipt_coverage"])
        final_only = self.folder / "stateless-final-only.jsonl"
        final_only.write_text(tail.read_text(encoding="utf-8").splitlines()[-1] + "\n", encoding="utf-8")
        result = self.run_cli("export_v2.py", host, final_only)
        self.assertEqual((result.returncode, result.stdout), (2, ""))
        coverage = json.loads(result.stderr)
        self.assertFalse(coverage["complete"])
        self.assertEqual(coverage["unresolved"][0]["reason"], "missing_served_attempt")

    def test_any_explicit_mode_on_relevant_outcome_event_is_unsupported(self):
        host = json.loads((HERE / "example.v2-host.synthetic.json").read_text())
        valid = [json.loads(line) for line in (HERE / "example.v2-trace.synthetic.jsonl").read_text().splitlines()]
        for event in ("outcome_plan", "outcome", "outcome_final"):
            for mode in (None, "", "authoritative_affinity_v2", "stateless_v2", "unknown", {"v": 2}, False):
                with self.subTest(event=event, mode=mode):
                    rows = copy.deepcopy(valid)
                    next(row for row in rows if row["event"] == event)["mode"] = mode
                    with self.assertRaisesRegex(ValueError, "unsupported receipt mode"):
                        export_v2.export(host, [json.dumps(r) for r in rows])

    def test_unrelated_marked_rows_and_nonreceipt_events_still_ignored(self):
        host = json.loads((HERE / "example.v2-host.synthetic.json").read_text())
        lines = (HERE / "example.v2-trace.synthetic.jsonl").read_text().splitlines()
        before = export_v2.export(host, lines)
        extras = [{"request_id": "another-request", "event": event, "mode": "unknown",
                   "untrusted": "fixture-not-a-key"} for event in export_v2._EVENTS]
        extras.append({"request_id": "r1", "event": "usage", "mode": "unknown"})
        self.assertEqual(export_v2.export(host, [*lines, *(json.dumps(r) for r in extras)]), before)
