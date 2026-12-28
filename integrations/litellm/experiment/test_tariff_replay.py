"""Checks a finished `run.py --tariff-suite`: LLMROUTER_TARIFF_SUITE_DIR names its folder.

Every bucket and charge is worked out again here from the served route, the
virtual time and the scenario card in the manifest, without tariffs.py.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run import read_jsonl, report, workload

SUITE = os.environ.get("LLMROUTER_TARIFF_SUITE_DIR")
SCENARIOS = ("equal-neutral", "warm-expensive-cold-cheap", "mixed-ttl", "below-minimum", "hidden-expiry")
TTL_S = {"5m": 300, "1h": 3600, None: 0}
OUTPUT_WORDS = 4  # "fixture response from <backend>"


def words(messages):
    return sum(len(m["content"].split()) for m in messages)


@unittest.skipUnless(SUITE, "set LLMROUTER_TARIFF_SUITE_DIR to the output of run.py --tariff-suite")
class ReplayedSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.suite = Path(SUITE)
        cls.manifests = {s: json.loads((cls.suite / s / "manifest.json").read_text()) for s in SCENARIOS}
        cls.rows = {s: [json.loads(line) for line in (cls.suite / s / "observations.jsonl").read_text().splitlines()]
                    for s in SCENARIOS}

    def arms(self, scenario):
        found = {}
        for row in self.rows[scenario]:
            found.setdefault((row["experiment_id"], row["arm"]), []).append(row)
        self.assertEqual([len(rows) for rows in found.values()], [13] * 4)
        return found

    def test_usage_and_charge_follow_from_the_served_route_and_the_virtual_clock(self):
        for scenario, manifest in self.manifests.items():
            card = manifest["scenario_card"]
            cases = {c["case_id"]: c for c in workload(manifest["seed"])}
            for arm, rows in self.arms(scenario).items():
                self.assertEqual([r["case_id"] for r in rows], list(cases))
                used = {(backend, session): 0 for backend, sessions in card["prewarmed"].items()
                        for session in sessions}
                for row in rows:
                    with self.subTest(scenario=scenario, arm=arm, case=row["case_id"]):
                        self.assertEqual(row["cost"]["source"], "fixture")
                        if row["status"] == "failure":
                            self.assertEqual(row["cost"]["usd"], 0)
                            self.assertNotIn("usage", row)
                            self.assertNotIn("served_route", row)
                            continue
                        backend = row["served_route"]["backend"]
                        rates, ttl = (card["backends"][backend][k] for k in ("rates", "ttl"))
                        messages = cases[row["case_id"]]["messages"]
                        now = manifest["case_at_virtual_s"][row["case_id"]]
                        prefix, total = words(messages[:1]), words(messages)
                        read = write = 0
                        if ttl and prefix >= card["min_cacheable_tokens"]:
                            last = used.get((backend, row["session_id"]))
                            warm = last is not None and now - last < TTL_S[ttl]
                            read, write = (prefix, 0) if warm else (0, prefix)
                            used[backend, row["session_id"]] = now
                        self.assertEqual(row["usage"], {
                            "source": "fixture", "input_tokens": total - read - write, "cache_read_tokens": read,
                            "cache_write_tokens": write, "cache_write_1h_tokens": write if ttl == "1h" else 0,
                            "total_input_tokens": total, "output_tokens": OUTPUT_WORDS})
                        usd = ((total - read - write) * rates["input_per_mtok"]
                               + read * rates["cache_read_per_mtok"]
                               + write * rates[f"cache_write_{ttl or '5m'}_per_mtok"]
                               + OUTPUT_WORDS * rates["output_per_mtok"]) / 1e6
                        self.assertAlmostEqual(row["cost"]["usd"], usd, places=12)

    def test_what_each_scenario_declares_holds_for_every_policy(self):
        def total(rows, key):
            return sum(r["usage"][key] for r in rows if "usage" in r)

        neutral = {round(sum(r["cost"]["usd"] for r in rows), 12) for rows in self.arms("equal-neutral").values()}
        self.assertEqual(len(neutral), 1)
        for rows in self.arms("below-minimum").values():
            self.assertEqual((total(rows, "cache_read_tokens"), total(rows, "cache_write_tokens")), (0, 0))
        for rows in self.arms("hidden-expiry").values():
            self.assertEqual(total(rows, "cache_read_tokens"), 0)

    def test_the_aggregate_keeps_ten_matched_groups_apart(self):
        lines = (self.suite / "observations.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line) for line in lines], [r for s in SCENARIOS for r in self.rows[s]])
        scorecard = json.loads((self.suite / "report.json").read_text())
        self.assertEqual(report(read_jsonl(lines)), scorecard)
        manifest = json.loads((self.suite / "manifest.json").read_text())
        self.assertEqual([manifest[k] for k in ("physical_policy_runs", "logical_requests", "logical_rows",
                                                "matched_groups")], [15, 195, 260, 10])
        self.assertEqual(manifest["scenarios"], list(SCENARIOS))
        self.assertEqual(len(scorecard["groups"]), 10)
        for group in scorecard["groups"]:
            pairs = group["paired_comparison"]
            self.assertEqual((pairs["matched_cases"], pairs["complete_pair_coverage"]), (13, True))
            self.assertTrue(pairs["cost_by_same_source"]["fixture"]["full_cohort_comparable"])
            self.assertEqual(pairs["quality_by_same_metric"], {})
            for arm in group["arms"].values():
                self.assertEqual(arm["status"], {"success": 12, "failure": 1, "cancelled": 0})
                self.assertEqual((arm["cost"]["rows_without_cost"], arm["rows_without_quality"]), (0, 13))
        published = json.dumps([self.manifests, manifest, scorecard]) + "".join(lines)
        for private in ("synthetic alpha stable prefix", "Synthetic replay response.", "fixture-tenant",
                        "llmrouter-local-fixture-key", "http://"):
            self.assertNotIn(private, published)

    def test_the_policies_ran_alike_and_the_sidecar_run_is_shared(self):
        for scenario, manifest in self.manifests.items():
            with self.subTest(scenario):
                self.assertEqual(manifest["workload_sha256"], self.manifests["equal-neutral"]["workload_sha256"])
                for audit in manifest["policy_audit"].values():
                    self.assertEqual(audit["provider_http_attempts"], 13)
                    self.assertEqual([f["http_status"] for f in audit["failed_attempts"]], [503])
                routes = manifest["policy_audit"]["native-affinity"]["backend_routes_by_session"]
                self.assertTrue(all(len(set(served)) == 1 for served in routes.values()))
                first, second = ([{k: v for k, v in row.items() if k != "experiment_id"} for row in rows]
                                 for (_, arm), rows in self.arms(scenario).items() if arm == "sidecar")
                self.assertEqual(first, second)
                for row in first:
                    if row["status"] == "success":
                        self.assertEqual(row["selected_route"], row["served_route"])


if __name__ == "__main__":
    unittest.main()
