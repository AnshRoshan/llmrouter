"""Exercise the task audit's source-checkout CLI, without any gateway/model calls."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "task_report.py"


class TaskReportTest(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads((HERE / "example.tasks.synthetic.json").read_text(encoding="utf-8"))
        self.labels = json.loads((HERE / "example.task-labels.synthetic.json").read_text(encoding="utf-8"))
        self.rows = [json.loads(line) for line in (HERE / "example.task-observations.synthetic.jsonl").read_text(encoding="utf-8").splitlines()]
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = Path(work.name)

    def cli(self, *, with_labels=True, status=0, manifest_text=None, input_text=None, stdin=False):
        manifest = self.directory / "manifest.json"
        labels = self.directory / "labels.json"
        observations = self.directory / "observations.jsonl"
        manifest.write_text(json.dumps(self.manifest) if manifest_text is None else manifest_text, encoding="utf-8")
        labels.write_text(json.dumps(self.labels), encoding="utf-8")
        data = "".join(json.dumps(row) + "\n" for row in self.rows) if input_text is None else input_text
        observations.write_text(data, encoding="utf-8")
        args = [sys.executable, "-B", str(SCRIPT), str(manifest), "-" if stdin else str(observations)]
        if with_labels:
            args += ["--labels", str(labels)]
        result = subprocess.run(args, input=data if stdin else None, text=True, capture_output=True, check=False, timeout=20)
        self.assertEqual(result.returncode, status, result.stderr + result.stdout[:500])
        if status:
            self.assertFalse(result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            return result.stderr
        self.assertFalse(result.stderr)
        return json.loads(result.stdout)

    def test_task_verdicts_are_independent_and_failed_spend_is_counted(self):
        report = self.cli()
        base, side = (report["arms"][arm] for arm in ("native_baseline", "sidecar"))
        for arm, total, score in ((base, .07, .4), (side, .06, .3)):
            self.assertEqual((arm["expected_tasks"], arm["expected_cases"], arm["observed_cases"]), (3, 5, 5))
            self.assertEqual(arm["task_verdicts"], {"success": 1, "failure": 1, "cancelled": 1, "unknown": 0})
            self.assertEqual(arm["mean_task_score"], score)
            self.assertEqual(arm["task_success_rate"], 1 / 3)
            self.assertEqual(arm["cost"]["usd_per_successful_task"], total)
            self.assertEqual(arm["cost"]["total_usd"], total)
            self.assertEqual(arm["tasks"][2]["cost"]["total_usd"], 0)
            self.assertIsNone(arm["tasks"][2]["cost"]["usd_per_successful_task"])
        self.assertEqual(base["tasks"][0]["observed_request_ids"], ["n-01", "n-02"])
        self.assertEqual(base["tasks"][0]["request_status"]["failure"], 1)
        self.assertEqual(base["tasks"][0]["verdict"], "success")  # intermediate failure recovered
        self.assertEqual(base["tasks"][1]["request_status"]["success"], 2)
        self.assertEqual(base["tasks"][1]["verdict"], "failure")  # both HTTP requests succeeded
        self.assertEqual(report["comparison"], {
            "complete_request_cohort": True, "complete_verdict_cohort": True, "complete_score_cohort": True,
            "comparable_cost_source": "fixture", "cost_quality_points": [
                {"arm": "native_baseline", "mean_task_score": .4, "successful_tasks": 1, "total_usd": .07, "cost_source": "fixture"},
                {"arm": "sidecar", "mean_task_score": .3, "successful_tasks": 1, "total_usd": .06, "cost_source": "fixture"},
            ]})
        # Same fixed cohort and declaration; log arrival order is not task order.
        self.rows.reverse()
        self.assertEqual(self.cli(stdin=True), report)

    def test_decimal_aggregation_does_not_create_false_price_differences(self):
        for r in self.rows:
            n = r["case_id"]
            r["cost"]["usd"] = ({"turn-01": .1, "turn-02": .2} if r["arm"] == "native_baseline"
                                 else {"turn-01": .3}).get(n, 0)
        report = self.cli()
        base, side = (report["arms"][arm] for arm in ("native_baseline", "sidecar"))
        self.assertEqual(base["cost"]["total_usd"], .3)
        self.assertEqual(side["cost"]["total_usd"], .3)
        self.assertEqual([p["total_usd"] for p in report["comparison"]["cost_quality_points"]], [.3, .3])

    def test_missing_same_case_in_both_arms_never_looks_complete(self):
        self.rows = [r for r in self.rows if r["case_id"] != "turn-02"]
        report = self.cli()
        for arm in report["arms"].values():
            self.assertEqual((arm["expected_cases"], arm["observed_cases"], arm["bound_task_verdicts"]), (5, 4, 2))
            recovery = arm["tasks"][0]
            self.assertTrue(recovery["label_present"])
            self.assertFalse(recovery["label_bound"])
            self.assertEqual(recovery["missing_case_ids"], ["turn-02"])
            self.assertIsNone(recovery["observed_request_ids"][1])
            self.assertIsNone(recovery["verdict"])
            self.assertIsNone(arm["task_success_rate"])
            self.assertIsNone(arm["cost"]["usd_per_successful_task"])
        self.assertEqual(report["comparison"], {"complete_request_cohort": False, "complete_verdict_cohort": False,
                                                 "complete_score_cohort": False, "comparable_cost_source": None,
                                                 "cost_quality_points": None})
        self.rows = []
        empty = self.cli()
        self.assertEqual(empty["arms"]["sidecar"]["task_verdicts"]["unknown"], 3)
        self.assertEqual(empty["arms"]["native_baseline"]["observed_cases"], 0)

    def test_existing_request_observations_without_task_labels_remain_unknown(self):
        # This is the pre-existing v1 example, including per-request quality, not task adjudication.
        self.rows = [json.loads(line) for line in (HERE / "example.synthetic.jsonl").read_text(encoding="utf-8").splitlines()]
        self.manifest.update(experiment_id="fixture-only", tasks=[{"task_id": "demo", "case_ids": ["turn-01", "turn-02", "turn-03"]}])
        report = self.cli(with_labels=False)
        self.assertIsNone(report["label_provenance"])
        self.assertTrue(report["comparison"]["complete_request_cohort"])
        self.assertFalse(report["comparison"]["complete_verdict_cohort"])
        for arm in report["arms"].values():
            self.assertEqual(arm["task_verdicts"], {"success": 0, "failure": 0, "cancelled": 0, "unknown": 1})
            self.assertIsNone(arm["mean_task_score"])
            self.assertIsNone(arm["cost"]["usd_per_successful_task"])
        self.assertEqual(report["arms"]["native_baseline"]["cost"]["total_usd"], .015)
        self.assertIsNone(report["arms"]["sidecar"]["cost"]["total_usd"])

    def test_missing_score_and_unknown_billed_failure_are_distinct(self):
        self.labels["labels"][0].pop("score")
        self.rows[0].pop("cost")  # a failed intermediate request might still have incurred charges
        report = self.cli()
        base = report["arms"]["native_baseline"]
        self.assertEqual(base["task_success_rate"], 1 / 3)
        self.assertIsNone(base["mean_task_score"])
        self.assertIsNone(base["cost"]["total_usd"])
        self.assertEqual(base["cost"]["unpriced_or_missing_cases"], 1)
        self.assertIsNone(base["cost"]["usd_per_successful_task"])
        self.assertTrue(report["comparison"]["complete_verdict_cohort"])
        self.assertFalse(report["comparison"]["complete_score_cohort"])
        self.assertIsNone(report["comparison"]["cost_quality_points"])

    def test_cost_provenance_never_pools_sources(self):
        # Invented rows exercise actual-provider schema's source distinctions; not real provider data.
        self.manifest["evidence"] = self.labels["evidence"] = "actual_provider"
        self.labels["source"] = "external"
        for row in self.rows:
            row["evidence"] = "actual_provider"
            row["cost"]["source"] = "invoice" if row["arm"] == "native_baseline" else "gateway_estimate"
        report = self.cli()
        self.assertEqual(report["arms"]["native_baseline"]["cost"]["usd_per_successful_task"], .07)
        self.assertIsNone(report["comparison"]["comparable_cost_source"])
        self.assertIsNone(report["comparison"]["cost_quality_points"])
        self.rows[0]["cost"]["source"] = "gateway_estimate"  # mixed sources within an arm
        report = self.cli()
        self.assertIsNone(report["arms"]["native_baseline"]["cost"]["total_usd"])
        self.assertIsNone(report["arms"]["native_baseline"]["cost"]["usd_per_successful_task"])

    def test_zero_successes_and_known_zero_costs(self):
        for label in self.labels["labels"]:
            label.update(verdict="failure", score=0)
        for row in self.rows:
            row["cost"]["usd"] = 0
        report = self.cli()
        for arm in report["arms"].values():
            self.assertEqual(arm["cost"]["total_usd"], 0)
            self.assertEqual(arm["mean_task_score"], 0)
            self.assertEqual(arm["task_success_rate"], 0)
            self.assertIsNone(arm["cost"]["usd_per_successful_task"])
        self.assertEqual(len(report["comparison"]["cost_quality_points"]), 2)
        # A priced zero per successful task also stays zero rather than null.
        self.labels["labels"][0]["verdict"] = "success"
        self.assertEqual(self.cli()["arms"]["native_baseline"]["cost"]["usd_per_successful_task"], 0)

    def test_manifest_observation_and_label_ambiguities_fail_closed(self):
        samples = copy.deepcopy((self.manifest, self.rows, self.labels))
        variants = (
            lambda m, r, l: m["tasks"].append(m["tasks"][0]),
            lambda m, r, l: m["tasks"][1]["case_ids"].append("turn-01"),
            lambda m, r, l: m["tasks"][0].update(task_id="sensitive input text"),
            lambda m, r, l: m.update(prompt="secret-data"),
            lambda m, r, l: r.append(r[0]),
            lambda m, r, l: r[1].update(request_id=r[0]["request_id"]),
            lambda m, r, l: r[0].update(case_id="extra"),
            lambda m, r, l: r[0].update(experiment_id="wrong"),
            lambda m, r, l: r[0].update(evidence="actual_provider"),
            lambda m, r, l: l.update(source="external"),
            lambda m, r, l: l.update(gateway="wrong"),
            lambda m, r, l: l.update(rubric=None),
            lambda m, r, l: l["labels"].append(l["labels"][0]),
            lambda m, r, l: l["labels"][0].update(request_ids=["n-02", "n-01"]),
            lambda m, r, l: l["labels"][0].update(verdict="unknown"),
            lambda m, r, l: l["labels"][0].update(score=True),
            lambda m, r, l: l["labels"][0].update(quality="secret-data"),
            lambda m, r, l: l["labels"][2].update(request_ids=["n-01", "n-04"]),
        )
        for i, change in enumerate(variants):
            with self.subTest(variant=i):
                self.manifest, self.rows, self.labels = copy.deepcopy(samples)
                change(self.manifest, self.rows, self.labels)
                self.assertNotIn("secret-data", self.cli(status=2))

    def test_bound_input_rejects_duplicate_keys_and_overlong_documents(self):
        bad = '{"schema":"fake",' + json.dumps(self.manifest)[1:]
        self.assertIn("duplicate JSON field", self.cli(manifest_text=bad, status=2))
        self.assertIn("exceed 1 MiB", self.cli(manifest_text=" " * 1_048_577, status=2))
        self.assertIn("exceeds 8 MiB", self.cli(input_text=" " * 1_048_577, status=2))
        unknown_extra = dict(self.rows[0], arbitrary="secret-data")
        # v1 intentionally discards arbitrary normalized observation metadata, never copies it to output.
        self.rows[0] = unknown_extra
        self.assertNotIn("secret-data", json.dumps(self.cli()))
