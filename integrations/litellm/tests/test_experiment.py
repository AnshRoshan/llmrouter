"""Contracts for the separate matched synthetic gateway experiment."""
from __future__ import annotations

import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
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
            experiment.run(11, out, task_evidence=True)
            manifest = json.loads((out / "manifest.json").read_text())
            rows = [json.loads(line) for line in (out / "observations.jsonl").read_text().splitlines()]
            result = json.loads((out / "report.json").read_text())
            # Verify the exporter is accepted by the existing reporter, without
            # a second definition of coverage, cost or quality.
            with (out / "observations.jsonl").open() as stream:
                self.assertEqual(experiment.report(experiment.read_jsonl(stream)), result)
            # Both portable task audits must reproduce from their own files on
            # the actual task CLI; no transport outcome supplies a task verdict.
            for baseline in ("native-default", "native-affinity"):
                directory = out / "task-evidence" / baseline
                task_manifest = json.loads((directory / "manifest.json").read_text())
                self.assertEqual(task_manifest["tasks"], [
                    {"task_id": "outage", "case_ids": ["outage-t01"]},
                    *[{"task_id": session, "case_ids": [f"{session}-t{turn:02d}" for turn in range(1, 5)]}
                      for session in ("s01", "s02", "s03")],
                ])
                rerun = subprocess.run([sys.executable, "-B", str(experiment.GATEWAY_EVAL / "task_report.py"),
                                        str(directory / "manifest.json"), str(directory / "observations.jsonl")],
                                       capture_output=True, text=True, check=True, timeout=20)
                task_audit = json.loads(rerun.stdout)
                self.assertEqual(task_audit, json.loads((directory / "report.json").read_text()))
                self.assertTrue(task_audit["comparison"]["complete_request_cohort"])
                self.assertIsNone(task_audit["comparison"]["cost_quality_points"])
                for arm in task_audit["arms"].values():
                    self.assertEqual((arm["expected_tasks"], arm["observed_cases"], arm["task_verdicts"]["unknown"]),
                                     (4, 13, 4))
                    self.assertIsNone(arm["cost"]["total_usd"])
                    self.assertIsNone(arm["cost"]["usd_per_successful_task"])
                    self.assertEqual(arm["tasks"][0]["request_status"], {"success": 0, "failure": 1, "cancelled": 0})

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


class TaskExportContract(unittest.TestCase):
    """No SDK/network: reuse the independent hand ledger and actual task CLI.

    These worker stubs test artifact wiring, not actual LiteLLM behavior. The
    actual replay above and tariff suite independently exercise real workers.
    """
    def setUp(self):
        gateway = experiment.GATEWAY_EVAL
        self.manifest = json.loads((gateway / "example.tasks.synthetic.json").read_text())
        self.labels = json.loads((gateway / "example.task-labels.synthetic.json").read_text())
        self.rows = [json.loads(line) for line in (gateway / "example.task-observations.synthetic.jsonl").read_text().splitlines()]
        self.session_by_case = {case: task["task_id"] for task in self.manifest["tasks"] for case in task["case_ids"]}
        self.cases = [{"case_id": case, "session_id": task, "messages": [{"content": "not-exported"}]}
                      for case, task in self.session_by_case.items()]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def run_stub(self, out, *, task_evidence=True, missing=None, unknown_cost=False, fail=False, suite=False):
        def worker(policy, seed, directory, scenario):
            # The cohort must already be on disk even before the first worker.
            scenario_out = out / scenario if suite else out
            for baseline in ("native-default", "native-affinity"):
                path = scenario_out / "task-evidence" / baseline / "manifest.json"
                self.assertEqual(path.exists(), task_evidence)
                if task_evidence:
                    doc = json.loads(path.read_text())
                    self.assertEqual(doc["tasks"], sorted(self.manifest["tasks"], key=lambda task: task["task_id"]))
                    self.assertFalse((path.parent / "report.json").exists())
            if fail:
                raise experiment.HarnessError("fixture worker interrupted")
            arm = "sidecar" if policy == "sidecar" else "native_baseline"
            result = []
            for row in self.rows:
                if row["arm"] != arm or row["case_id"] == missing:
                    continue
                values = {k: copy.deepcopy(v) for k, v in row.items()
                          if k not in ("schema", "experiment_id", "gateway", "evidence", "arm")}
                values["session_id"] = self.session_by_case[row["case_id"]]
                if unknown_cost and row["status"] == "failure":
                    values.pop("cost", None)
                result.append(values)
            return {"observations": result, "audit": {}}

        with patch.object(experiment, "version", return_value=experiment.PIN), \
             patch.object(experiment, "workload", return_value=self.cases), \
             patch.object(experiment, "_run_worker", side_effect=worker):
            args = ["--seed", "11", "--out", str(out)]
            if task_evidence:
                args.append("--task-evidence")
            if suite:
                args.append("--tariff-suite")
            self.assertEqual(experiment.main(args), 2 if fail or (suite and task_evidence and missing) else 0)

    def task_cli(self, directory, labels=None):
        args = [sys.executable, "-B", str(experiment.GATEWAY_EVAL / "task_report.py"),
                str(directory / "manifest.json"), str(directory / "observations.jsonl")]
        if labels is not None:
            label_file = self.root / "external-labels.json"
            label_file.write_text(json.dumps(labels), encoding="utf-8")
            args += ["--labels", str(label_file)]
        result = subprocess.run(args, capture_output=True, text=True, check=True, timeout=20)
        self.assertFalse(result.stderr)
        return json.loads(result.stdout)

    def test_opt_in_split_is_lossless_and_does_not_change_the_original_reports(self):
        out, default = self.root / "opt-in", self.root / "default"
        self.run_stub(out)
        self.run_stub(default, task_evidence=False)
        for artifact in ("manifest.json", "report.json", "observations.jsonl"):
            self.assertEqual((out / artifact).read_bytes(), (default / artifact).read_bytes())
        self.assertFalse((default / "task-evidence").exists())
        all_rows = (out / "observations.jsonl").read_text().splitlines()
        regrouped = []
        for baseline in ("native-default", "native-affinity"):
            directory = out / "task-evidence" / baseline
            manifest = json.loads((directory / "manifest.json").read_text())
            self.assertNotIn("not-exported", json.dumps(manifest))
            group_lines = (directory / "observations.jsonl").read_text().splitlines()
            self.assertEqual(group_lines, [line for line in all_rows if json.loads(line)["experiment_id"] == manifest["experiment_id"]])
            regrouped.extend(group_lines)
            result = self.task_cli(directory)
            self.assertEqual(result, json.loads((directory / "report.json").read_text()))
            self.assertTrue(result["comparison"]["complete_request_cohort"])
            self.assertIsNone(result["comparison"]["cost_quality_points"])
            self.assertIsNone(result["label_provenance"])
            for arm, total in (("native_baseline", .07), ("sidecar", .06)):
                a = result["arms"][arm]
                self.assertEqual((a["expected_tasks"], a["expected_cases"], a["observed_cases"]), (3, 5, 5))
                self.assertEqual(a["cost"]["total_usd"], total)
                self.assertIsNone(a["cost"]["usd_per_successful_task"])
                self.assertEqual(a["task_verdicts"]["unknown"], 3)
            # Separate independent labels bind exact observed IDs. Reuse the
            # pre-existing manually adjudicated fixture, not status-derived labels.
            labels = {**self.labels, **{k: manifest[k] for k in ("experiment_id", "gateway", "evidence")}}
            adjudicated = self.task_cli(directory, labels)
            for arm, total, score in (("native_baseline", .07, .4), ("sidecar", .06, .3)):
                a = adjudicated["arms"][arm]
                self.assertEqual(a["cost"]["usd_per_successful_task"], total)
                self.assertEqual(a["mean_task_score"], score)
                self.assertEqual(a["task_verdicts"], {"success": 1, "failure": 1, "cancelled": 1, "unknown": 0})
        self.assertEqual(all_rows, regrouped)

    def test_both_arms_missing_and_unpriced_failure_stay_unknown(self):
        out = self.root / "incomplete"
        self.run_stub(out, missing="turn-02", unknown_cost=True)
        directory = out / "task-evidence" / "native-default"
        manifest = json.loads((directory / "manifest.json").read_text())
        labels = {**self.labels, **{k: manifest[k] for k in ("experiment_id", "gateway", "evidence")}}
        result = self.task_cli(directory, labels)
        self.assertFalse(result["comparison"]["complete_request_cohort"])
        self.assertIsNone(result["comparison"]["cost_quality_points"])
        for arm in result["arms"].values():
            self.assertEqual((arm["expected_cases"], arm["observed_cases"], arm["bound_task_verdicts"]), (5, 4, 2))
            self.assertIsNone(arm["cost"]["total_usd"])
            self.assertIsNone(arm["cost"]["usd_per_successful_task"])
            self.assertIsNone(arm["task_success_rate"])

    def test_complete_labels_with_unknown_failed_charge_do_not_create_a_cost_quality_point(self):
        out = self.root / "unpriced-failure"
        self.run_stub(out, unknown_cost=True)
        directory = out / "task-evidence" / "native-default"
        manifest = json.loads((directory / "manifest.json").read_text())
        labels = {**self.labels, **{k: manifest[k] for k in ("experiment_id", "gateway", "evidence")}}
        result = self.task_cli(directory, labels)
        self.assertTrue(result["comparison"]["complete_request_cohort"])
        self.assertTrue(result["comparison"]["complete_verdict_cohort"])
        self.assertTrue(result["comparison"]["complete_score_cohort"])
        self.assertIsNone(result["comparison"]["cost_quality_points"])
        native, sidecar = (result["arms"][arm] for arm in ("native_baseline", "sidecar"))
        self.assertEqual(native["task_success_rate"], 1 / 3)
        self.assertEqual(native["cost"]["unpriced_or_missing_cases"], 1)
        self.assertIsNone(native["cost"]["total_usd"])
        self.assertIsNone(native["cost"]["usd_per_successful_task"])
        self.assertEqual(sidecar["cost"]["usd_per_successful_task"], .06)

    def test_suite_refuses_symmetric_missing_cases_before_aggregate(self):
        out = self.root / "partial-suite"
        # The separate hand ledger is not the tariff runner's own case-ID
        # format. Only the unused virtual-time metadata needs a test stub;
        # the actual tariff suite exercises real clock/tariff calculations.
        with patch.object(type(experiment.SCENARIOS["equal-neutral"]), "at_s", return_value=0):
            self.run_stub(out, missing="turn-02", suite=True)
        scenario = out / "equal-neutral"
        # Existing request-level comparison sees matching surviving rows.
        request_report = json.loads((scenario / "report.json").read_text())
        self.assertTrue(all(group["paired_comparison"]["complete_pair_coverage"]
                            for group in request_report["groups"]))
        # The opt-in predeclared cohort correctly recognizes missing rows.
        for baseline in ("native-default", "native-affinity"):
            directory = scenario / "task-evidence" / baseline
            result = self.task_cli(directory)
            self.assertFalse(result["comparison"]["complete_request_cohort"])
            self.assertEqual(result, json.loads((directory / "report.json").read_text()))
        self.assertFalse((out / "report.json").exists())
        self.assertFalse((out / "manifest.json").exists())
        self.assertFalse((out / "observations.jsonl").exists())

    def test_complete_opt_in_suite_and_legacy_unflagged_suite_keep_existing_aggregate(self):
        complete, legacy = self.root / "complete-suite", self.root / "legacy-suite"
        with patch.object(type(experiment.SCENARIOS["equal-neutral"]), "at_s", return_value=0):
            self.run_stub(complete, suite=True)
            # The legacy mode is intentionally unchanged: only the opt-in
            # suite adds predeclared task coverage to the promotion gate.
            self.run_stub(legacy, missing="turn-02", suite=True, task_evidence=False)
        self.assertEqual(len(list(complete.glob("*/task-evidence/*/report.json"))), 10)
        self.assertFalse(any(legacy.glob("*/task-evidence")))
        for out, cases in ((complete, 5), (legacy, 4)):
            report = json.loads((out / "report.json").read_text())
            self.assertEqual(len(report["groups"]), 10)
            self.assertTrue(all(g["paired_comparison"]["matched_cases"] == cases for g in report["groups"]))

    def test_worker_interruption_preserves_only_predeclared_cohort(self):
        out = self.root / "interrupted"
        self.run_stub(out, fail=True)
        self.assertFalse((out / "report.json").exists())
        for baseline in ("native-default", "native-affinity"):
            directory = out / "task-evidence" / baseline
            self.assertEqual(list(directory.iterdir()), [directory / "manifest.json"])

    def test_wrong_group_session_or_duplicate_is_rejected_before_any_task_report(self):
        for variant in ("wrong-group", "wrong-session", "duplicate"):
            with self.subTest(variant=variant):
                out = self.root / variant
                manifests = experiment._declare_task_groups(out, self.cases, "loopback", 11)
                first = self.rows[0]
                row = {**first, **experiment._group("loopback", "native-default", 11),
                       "session_id": self.session_by_case[first["case_id"]]}
                if variant == "wrong-group":
                    row["experiment_id"] = "unplanned-group"
                elif variant == "wrong-session":
                    row["session_id"] = "unplanned-session"
                rows = [row, row] if variant == "duplicate" else [row]
                with self.assertRaises((ValueError, experiment.HarnessError)):
                    experiment._write_task_evidence(out, manifests, rows)
                self.assertFalse(any(out.rglob("report.json")))


if __name__ == "__main__":
    unittest.main()
