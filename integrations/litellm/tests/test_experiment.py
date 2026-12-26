"""Contracts for the separate matched synthetic gateway experiment."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

_HARNESS = Path(__file__).resolve().parent.parent / "experiment" / "run.py"
_spec = importlib.util.spec_from_file_location("loopback_experiment", _HARNESS)
assert _spec is not None and _spec.loader is not None
experiment = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(experiment)


class ReplayContract(unittest.TestCase):
    def test_workload_and_worker_environment_are_reproducible_and_isolated(self):
        cases = experiment.workload(11)
        self.assertEqual(cases, experiment.workload(11))
        self.assertEqual(len(cases), 13)
        self.assertEqual(len({c["case_id"] for c in cases}), len(cases))
        self.assertTrue(cases[-1]["expect_failure"])
        self.assertFalse(any(c["expect_failure"] for c in cases[:-1]))
        by_session = {}
        for case in cases[:-1]:
            by_session.setdefault(case["session_id"], []).append(case["messages"])
        self.assertEqual(set(by_session), {"s01", "s02", "s03"})
        self.assertEqual(len({messages[0][0]["content"] for messages in by_session.values()}), 3)
        for session, messages in by_session.items():
            self.assertEqual(len(messages), 4)
            self.assertEqual([len(m) for m in messages], [2, 4, 6, 8])
            self.assertEqual(len({m[0]["content"] for m in messages}), 1)
            eligible_prefix = len(messages[0][0]["content"].split()) >= 32
            self.assertEqual(eligible_prefix, session != "s03")

        with patch.dict(os.environ, {"OPENAI_API_KEY": "must-not-be-inherited",
                                     "HTTPS_PROXY": "must-not-be-inherited",
                                     "LITELLM_API_BASE": "must-not-be-inherited"}):
            env = experiment._env(Path("fixture-home"))
        for key in ("OPENAI_API_KEY", "HTTPS_PROXY", "LITELLM_API_BASE"):
            self.assertNotIn(key, env)
        self.assertEqual(env["LITELLM_OFFLINE_MODE"], "True")
        self.assertEqual(env["LITELLM_LOCAL_MODEL_COST_MAP"], "True")
        fleet = json.loads(experiment.FLEET_PATH.read_text())
        primary = experiment._sdk_rates(fleet, "local-primary")
        alternate = experiment._sdk_rates(fleet, "local-alternate")
        self.assertEqual(primary["input_cost_per_token"], 0.000001)
        self.assertEqual(primary["output_cost_per_token"], 0.000002)
        self.assertAlmostEqual(primary["cache_read_input_token_cost"], 0.0000001)
        self.assertEqual(alternate, {k: v * 2 for k, v in primary.items()})

    @unittest.skipUnless(importlib.util.find_spec("litellm"), "install pinned optional SDK")
    def test_actual_three_policy_replay_normalizes_two_matched_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "out"
            experiment.run(11, out)
            manifest = json.loads((out / "manifest.json").read_text())
            rows = [json.loads(line) for line in (out / "observations.jsonl").read_text().splitlines()]
            result = json.loads((out / "report.json").read_text())
            # Verify the exporter is accepted by the existing reporter, without
            # a second definition of coverage, cost or quality.
            with (out / "observations.jsonl").open() as stream:
                self.assertEqual(experiment.report(experiment.read_jsonl(stream)), result)

        self.assertEqual(manifest["physical_policy_runs"], 3)
        self.assertEqual(manifest["cases_per_policy"], 13)
        self.assertEqual(manifest["logical_rows"], 52)
        self.assertTrue(manifest["sidecar_replay_reused_across_pairwise_groups"])
        self.assertEqual(manifest["excluded_backends"], ["local-denied"])
        self.assertEqual(len(rows), 52)
        serialized = json.dumps([manifest, rows, result])
        for private_field in ("synthetic alpha stable prefix", "Synthetic replay response.",
                              "fixture-tenant", "llmrouter-local-fixture-key", "http://127.0.0.1"):
            self.assertNotIn(private_field, serialized)
        self.assertEqual(len(result["groups"]), 2)
        self.assertTrue(all(row["evidence"] == "synthetic" for row in rows))
        self.assertTrue(all("cost" not in row and "quality" not in row for row in rows))
        self.assertTrue(all(row["fallback"] is False and row["response_cache_hit"] is False for row in rows))
        self.assertTrue(all("selected_route" not in row for row in rows if row["arm"] == "native_baseline"))
        sidecar_by_case = {}
        for row in rows:
            if row["status"] == "failure":
                self.assertNotIn("usage", row)
                self.assertNotIn("served_route", row)
            else:
                self.assertIn(row["served_route"]["backend"], {"local-primary", "local-alternate"})
                usage = row["usage"]
                self.assertEqual(usage["source"], "fixture")
                self.assertEqual(usage["total_input_tokens"], usage["input_tokens"]
                                 + usage["cache_read_tokens"] + usage["cache_write_tokens"])
                # The first turn is cold in every independent arm; short prefixes
                # remain ineligible. Do not require native shuffle to migrate.
                if row["case_id"].endswith("t01") or row["session_id"] == "s03":
                    self.assertEqual(usage["cache_read_tokens"], 0)
                if row["arm"] == "sidecar":
                    self.assertEqual(row["selected_route"], row["served_route"])
            if row["arm"] == "sidecar":
                normalized = {k: v for k, v in row.items() if k != "experiment_id"}
                self.assertEqual(sidecar_by_case.setdefault(row["case_id"], normalized), normalized)

        for group in result["groups"]:
            matched = group["paired_comparison"]
            self.assertEqual(matched["matched_cases"], 13)
            self.assertTrue(matched["complete_pair_coverage"])
            self.assertEqual(matched["cost_by_same_source"], {})
            self.assertEqual(matched["quality_by_same_metric"], {})
            for arm in group["arms"].values():
                self.assertEqual(arm["status"], {"success": 12, "failure": 1, "cancelled": 0})
                self.assertEqual(arm["usage"]["rows_with_usage"], 12)
                self.assertEqual(arm["cost"]["rows_without_cost"], 13)
                self.assertEqual(arm["rows_without_quality"], 13)
                self.assertEqual(arm["missing_served_route"], 1)

        audit = manifest["policy_audit"]
        self.assertTrue(audit["native-affinity"]["native_affinity_callback_enabled"])
        self.assertFalse(audit["native-default"]["native_affinity_callback_enabled"])
        self.assertFalse(audit["sidecar"]["native_affinity_callback_enabled"])
        self.assertEqual(audit["sidecar"]["sidecar_http"],
                         [{"method": "GET", "status": 200}] +
                         [{"method": "POST", "status": 200}] * 13)
        self.assertEqual(audit["native-affinity"]["sidecar_http"], [])
        self.assertEqual(audit["native-default"]["sidecar_http"], [])
        for policy in experiment.POLICIES:
            self.assertEqual(audit[policy]["provider_http_attempts"], 13)
            self.assertEqual(len(audit[policy]["failed_attempts"]), 1)
            self.assertEqual(audit[policy]["failed_attempts"][0]["http_status"], 503)
        for session, selected in audit["native-affinity"]["backend_routes_by_session"].items():
            self.assertEqual(len(selected), 4)
            self.assertEqual(len(set(selected)), 1)
        tuned = [r for r in rows if "native-affinity" in r["experiment_id"]
                 and r["arm"] == "native_baseline" and r["status"] == "success"]
        self.assertEqual(sum(r["usage"]["cache_read_tokens"] > 0 for r in tuned), 6)
        sidecar = [r for r in rows if "native-affinity" in r["experiment_id"]
                   and r["arm"] == "sidecar" and r["status"] == "success"]
        self.assertEqual(sum(r["usage"]["cache_read_tokens"] > 0 for r in sidecar), 6)


if __name__ == "__main__":
    unittest.main()
