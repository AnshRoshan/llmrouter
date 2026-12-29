"""Drive the same checkout-only command a contributor can run without dependencies."""
import json
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "llmrouter/eval/trials/cache_return.py"


def cli(*args):
    return subprocess.check_output([sys.executable, "-ISB", str(SCRIPT), *args], text=True,
                                   cwd=ROOT, timeout=30)


class CacheReturnTrial(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = cli("--json")
        cls.report = json.loads(cls.raw)
        cls.sessions = cls.report["sessions"]

    def test_independent_expected_ledger(self):
        oracle = json.loads(Path(__file__).with_name("fixtures").joinpath(
            "cache-return-oracle-v1.json").read_text(encoding="utf-8"))
        for name, arm, routes, charges, total in oracle["cases"]:
            with self.subTest(name=name, arm=arm):
                case = self.sessions[name][arm]
                self.assertEqual([t["served"] for t in case["turns"]], list(routes))
                self.assertEqual([t["prefixNanoUsd"] for t in case["turns"]], charges)
                self.assertEqual(case["totalPrefixNanoUsd"], total)
                self.assertTrue(case["completed"])
        turn = self.sessions["A-partial"]["prefer-A"]["turns"][-1]
        a, = turn["attempts"]
        self.assertEqual((a["readTokens"], a["writtenTokens"]), (60000, 40000))

    def test_task_coverage_and_host_eligibility(self):
        for cases in self.sessions.values():
            pools = [[t["eligible"] for t in arm["turns"]] for arm in cases.values()]
            self.assertTrue(all(line == pools[0] for line in pools))
            for arm in cases.values():
                for t in arm["turns"]:
                    if t["selected"] is not None:
                        self.assertIn(t["selected"], t["eligible"])
                        self.assertEqual(t["attempts"][0]["route"], t["selected"])
                    if t["served"] is not None:
                        self.assertIn(t["served"], t["eligible"])
        fixed = self.sessions["both-retained"]["fixed-A"]
        self.assertFalse(fixed["completed"])
        row = fixed["turns"][2]
        self.assertEqual((row["selected"], row["served"], row["attempts"]), (None, None, []))
        failed = self.sessions["failed-unknown-charge"]["experimental-evidence"]
        row = failed["turns"][2]
        self.assertEqual((row["selected"], row["served"]), ("B", None))
        self.assertEqual(row["attempts"], [{"route": "B", "outcome": "failed", "prefixNanoUsd": None}])
        self.assertIsNone(failed["totalPrefixNanoUsd"])
        self.assertFalse(failed["completed"])
        zero = self.sessions["rejected-priced-zero"]["experimental-evidence"]
        self.assertEqual(zero["turns"][2]["attempts"][0]["prefixNanoUsd"], 0)
        self.assertIsNotNone(zero["totalPrefixNanoUsd"])
        self.assertFalse(zero["completed"])
        # Failure must not warm B for the next decision.
        self.assertEqual(failed["turns"][-1]["visibleMatchingTokens"]["B"], 0)

    def test_no_hindsight_and_no_fixture_oracle_leak(self):
        worlds = self.report["hypotheticalSnapshots"]
        early, late, never = (worlds[name][0] for name in ("early", "delayed", "no-refresh"))
        self.assertEqual(early["time"], 301)
        self.assertEqual((early["visibleMatchingTokens"]["A"], early["selected"]), (100000, "A"))
        self.assertEqual((late["visibleMatchingTokens"], late["selected"]), ({"A": None, "B": 0}, "B"))
        self.assertEqual(late["selectedIfUnknownFullyWarm"], "A")
        # Identical decision-time inputs => identical picks under both unknown-cache assumptions.
        for key in ("time", "visibleMatchingTokens", "evidenceAgeSeconds", "selected", "selectedIfUnknownFullyWarm"):
            self.assertEqual(late[key], never[key])
        self.assertEqual(late["ifChosenPrefixNanoUsd"], {"A": 30000000, "B": 125000000})
        self.assertEqual(never["ifChosenPrefixNanoUsd"], {"A": 375000000, "B": 125000000})
        # Inspection produces no bill or simulated delivery.
        self.assertNotIn("served", late)
        self.assertNotIn("attempts", late)

    def test_arrival_does_not_extend_lifetime_and_peeking_does_not_refresh(self):
        late = self.report["hypotheticalSnapshots"]["delayed"]
        self.assertEqual([s["time"] for s in late], [301, 306, 539, 540])
        self.assertEqual([s["evidenceAgeSeconds"]["A"] for s in late], [301, 66, 299, 300])
        self.assertEqual([s["visibleMatchingTokens"]["A"] for s in late], [None, 100000, 100000, None])
        self.assertEqual([s["ifChosenPrefixNanoUsd"]["A"] for s in late],
                         [30000000, 30000000, 30000000, 375000000])

    def test_adverse_hidden_eviction_and_actual_recorded_router_baseline(self):
        for name in ("both-retained", "only-A-retained", "hidden-eviction"):
            actual = self.sessions[name]["recorded-router"]["turns"]
            self.assertEqual([t["selected"] for t in actual], list("AABB"))
        favorable = self.sessions["only-A-retained"]
        adverse = self.sessions["hidden-eviction"]
        self.assertEqual(favorable["experimental-evidence"]["turns"][-1]["visibleMatchingTokens"],
                         adverse["experimental-evidence"]["turns"][-1]["visibleMatchingTokens"])
        self.assertLess(favorable["experimental-evidence"]["totalPrefixNanoUsd"],
                        favorable["recorded-router"]["totalPrefixNanoUsd"])
        self.assertGreater(adverse["experimental-evidence"]["totalPrefixNanoUsd"],
                           adverse["recorded-router"]["totalPrefixNanoUsd"])

    def test_reproducible_cli_and_human_summary(self):
        self.assertEqual(self.raw, cli("--json"))
        table = cli()
        self.assertIn("Synthetic prefix-only USD", table)
        self.assertIn("failed-unknown-charge", table)
        self.assertIn("?*", table)
        self.assertIn("early: A, delayed: B, no-refresh: B", table)
