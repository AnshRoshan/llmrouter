"""Exercise the documented checkout CLI; no imports of or calls to providers."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
SCRIPT = BASE / "eval/trials/quota_replay.py"
WORK = SCRIPT.with_name("five-turn-workload.json")
GOLD = BASE / "tests/fixtures/five-turn-reset-v1.json"


class TestQuotaReplay(unittest.TestCase):
    def cli(self, *args, status=0):
        cmd = [sys.executable, "-IB", str(SCRIPT), "--json", *map(str, args)]
        result = subprocess.run(cmd, text=True, capture_output=True, check=False, timeout=15)
        self.assertEqual(result.returncode, status, result.stderr + result.stdout[:500])
        if status == 2:
            self.assertFalse(result.stdout)
            self.assertNotIn("Traceback", result.stderr)
            return
        return json.loads(result.stdout)

    def temporary_json(self, data):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_five_turn_reset_timing_and_tariff_matrix(self):
        # The same five-turn cohort: a reset before turn 6 is outside the
        # observation horizon, so the custom workload has no in-window reset.
        matrix = {
            4: ("AABAA", {"reference": [2, 6], "equal-price": [10, 10], "expensive-primary": [14, 12]}),
            5: ("AABBA", {"reference": [4, 6], "equal-price": [10, 10], "expensive-primary": [13, 12]}),
            6: ("AABBB", {"reference": [6, 6], "equal-price": [10, 10], "expensive-primary": [12, 12]}),
        }
        for reset, (switch_path, totals) in matrix.items():
            with self.subTest(reset_before=reset):
                work = json.loads(WORK.read_text(encoding="utf-8"))
                if reset == 4:
                    work["events"][1]["turn"] = 4
                elif reset == 6:
                    work["events"] = [e for e in work["events"] if e["event"] != "quota_reset"]
                report = self.cli() if reset == 5 else self.cli("--workload", self.temporary_json(work))
                self.assertEqual(report["evidence"], "simulated")
                self.assertEqual(report["units"], "fixture units only")
                self.assertEqual(report["workloadDeclaration"], work)
                if reset == 5:
                    self.assertEqual(report["oracle"], {"scenario": "reference", "matched": True, "mismatches": []})
                else:
                    self.assertIsNone(report["oracle"])
                self.assertEqual({k: [p["totalCost"] for p in v] for k, v in report["scenarios"].items()}, totals)
                for tariff, cases in report["scenarios"].items():
                    self.assertEqual([c["policy"] for c in cases], ["switch_back", "sticky"])
                    for case, path in zip(cases, (switch_path, "AABBB")):
                        with self.subTest(tariff=tariff, policy=case["policy"]):
                            rows = case["turns"]
                            self.assertEqual((case["successfulTurns"], case["totalTurns"], case["taskSucceeded"]), (5, 5, True))
                            self.assertEqual(case["costPerSuccessfulTask"], case["totalCost"])
                            self.assertEqual([r["turn"] for r in rows], list(range(1, 6)))
                            self.assertEqual([r["served"] for r in rows], list(path))
                            self.assertEqual(sum(len(r["attempts"]) for r in rows), 6)
                            for turn, (row, served) in enumerate(zip(rows, path), 1):
                                eligible = ["A", "B"] if turn <= 3 or turn >= reset else ["B"]
                                self.assertEqual(row["eligible"], eligible)
                                self.assertTrue(row["success"])
                                self.assertEqual(row["selected"], "A" if turn == 3 else served)
                                attempts = [{"route": served, "outcome": "served",
                                             "cost": work["tariffs"][tariff][served]}]
                                if turn == 3:
                                    attempts.insert(0, {"route": "A", "outcome": "quota_rejection", "cost": 0})
                                self.assertEqual(row["attempts"], attempts)
                                self.assertEqual(row["cost"], sum(a["cost"] for a in attempts))

    def test_report_embeds_exact_validated_workload(self):
        built_in = self.cli()
        self.assertEqual(built_in["workloadDeclaration"], json.loads(WORK.read_text(encoding="utf-8")))
        work = json.loads(WORK.read_text(encoding="utf-8"))
        work["id"] = "custom"
        work["routes"].reverse()
        work["turns"] = 6
        work["events"][1]["turn"] = 6
        work["tariffs"]["reference"]["rejection"] = 1
        workload = self.temporary_json(work)
        report = self.cli("--workload", workload)
        self.assertEqual(report["workload"], "custom")
        self.assertEqual(report["workloadDeclaration"], work)
        self.assertEqual(report, self.cli("--workload", workload))

    def test_expected_outcomes_never_drive_observations(self):
        gold = json.loads(GOLD.read_text(encoding="utf-8"))
        gold["cases"][0]["turns"][2]["served"] = "A"
        gold["cases"][1]["expectedCost"] = 0
        bad = self.cli("--expect", self.temporary_json(gold), status=1)
        good = self.cli()
        self.assertEqual(bad["scenarios"], good["scenarios"])
        self.assertEqual(bad["workloadDeclaration"], good["workloadDeclaration"])
        self.assertEqual(bad["oracle"]["mismatches"], ["switch_back.turns[3].served", "sticky.expectedCost"])

    def test_reset_changes_decisions_without_changing_oracle(self):
        work = json.loads(WORK.read_text(encoding="utf-8"))
        work["events"][1]["turn"] = 4
        report = self.cli("--workload", self.temporary_json(work), "--expect", GOLD, status=1)
        switch, sticky = report["scenarios"]["reference"]
        self.assertEqual([r["served"] for r in switch["turns"]], ["A","A","B","A","A"])
        self.assertEqual([r["served"] for r in sticky["turns"]], ["A","A","B","B","B"])
        self.assertEqual([p["totalCost"] for p in (switch, sticky)], [2, 6])
        self.assertIn("events", report["oracle"]["mismatches"])

    def test_all_routes_unavailable_then_recover(self):
        work = json.loads(WORK.read_text(encoding="utf-8"))
        work["events"].append({"turn": 3, "route": "B", "when": "on_attempt", "event": "quota_rejection"})
        work["tariffs"]["reference"]["rejection"] = 3
        report = self.cli("--workload", self.temporary_json(work))
        self.assertIsNone(report["oracle"])
        for case in report["scenarios"]["reference"]:
            t3, t4, t5 = case["turns"][2:]
            self.assertEqual([a["outcome"] for a in t3["attempts"]], ["quota_rejection"] * 2)
            self.assertEqual((t3["selected"], t3["served"], t3["cost"]), ("A", None, 6))
            self.assertEqual((t4["selected"], t4["served"], t4["attempts"], t4["success"]), (None,None,[],False))
            self.assertEqual((t5["eligible"], t5["served"]), (["A"],"A"))
            self.assertEqual((case["totalCost"], case["successfulTurns"], case["taskSucceeded"]), (6,3,False))
            self.assertIsNone(case["costPerSuccessfulTask"])

    def test_reject_incomplete_or_ambiguous_workloads(self):
        for change in (lambda w: w["tariffs"]["reference"].pop("rejection"),
                       lambda w: w["tariffs"]["reference"].update(A=None),
                       lambda w: w["tariffs"]["reference"].update(B=False),
                       lambda w: w["events"].append(w["events"][0]),
                       lambda w: w["events"][0].update(when="before_selection"),
                       lambda w: w["events"][1].update(turn=6),
                       lambda w: w.update(cases=[])):
            with self.subTest(change=change):
                work = json.loads(WORK.read_text(encoding="utf-8"))
                change(work)
                self.cli("--workload", self.temporary_json(work), status=2)
