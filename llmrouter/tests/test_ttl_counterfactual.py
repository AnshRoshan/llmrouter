"""Actual checkout CLI with independent integer-dollar and expiry anchors."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "llmrouter/eval/trials/ttl_counterfactual.py"
A, B, LOCAL = "cloud-region-a", "cloud-region-b", "local-region-a"
LANES = ("ordinaryInput", "cacheRead", "cacheWrite5m", "cacheWrite1h", "output")


def invoke(*args):
    return subprocess.run([sys.executable, "-ISB", str(SCRIPT), *args], cwd=ROOT,
                          capture_output=True, timeout=30)


class TTLComparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = invoke()
        if result.returncode or result.stderr:
            raise AssertionError(result.stderr.decode())
        cls.raw = result.stdout
        cls.report = json.loads(cls.raw)
        cls.cases = {(c["pair"]["backend_id"], c["scenario"]): c for c in cls.report["cases"]}

    def check_totals(self, backend, scenario, short, long):
        case = self.cases[backend, scenario]
        self.assertEqual(case["arms"]["5m"]["totalForecastNanoUsd"], short)
        self.assertEqual(case["arms"]["1h"]["totalForecastNanoUsd"], long)
        self.assertEqual(case["longMinusShortNanoUsd"], long - short)

    def events(self, backend, scenario, tier):
        return [r["cacheEvent"] for r in self.cases[backend, scenario]["arms"][tier]["rows"]]

    def test_pinned_compiler_and_actual_existing_sdk_probe(self):
        report = self.report
        self.assertEqual(report["schema"], "llmrouter.ttl-counterfactual-report.v1")
        self.assertEqual(report["asOfUtc"], "2026-01-01T00:00:00Z")
        self.assertEqual(report["baseFleetSha256"], "5d0768b401d785526b6a98fe82ded5652c7f32214c11a7af456c0e3da8e03b3c")
        self.assertEqual(report["catalogSha256"], "6fcaa4ae01f33b1a70715ce2397c1b3ad2e79995cc341403a11d0be3c4b4fc33")
        self.assertEqual(report["compiledFleetSha256"], "364a3df7e8a3f95e6495ce1c7fec175187473385a9643b1621d17059d2bbcaba")
        probes = report["existingDecisionOnlyProbe"]
        self.assertEqual([p["pair"] for p in probes], [
            {"model_id": "example/cloud-large", "backend_id": b} for b in (A, B)])
        for p in probes:
            self.assertEqual((p["prefixTokens"], p["inputTokens"], p["expectedGapSeconds"], p["expectedTurns"]),
                             (4000, 4100, 600, 2))
            self.assertEqual(p["ttlBySegment"], {"system": "1h"})
        self.assertEqual(report["ttlSeconds"], {"5m": 300, "1h": 3600})
        self.assertEqual(len(self.cases), 21)
        self.assertEqual(len(self.cases), len(report["cases"]))

    def test_independent_common_workload_reversal_and_eviction_anchors(self):
        # A: short write 4000*11, long write 4000*20, read 4000*.25;
        # B: 4000*3, 4000*5, read 4000*4. Ordinary and output stay fixed.
        self.check_totals(A, "gap600", 92_000_000, 85_000_000)
        self.check_totals(B, "gap600", 32_400_000, 44_400_000)
        self.check_totals(A, "gap600-eviction", 92_000_000, 164_000_000)
        self.check_totals(B, "gap600-eviction", 32_400_000, 48_400_000)
        for b in (A, B):
            for tier in ("5m", "1h"):
                nominal = self.cases[b, "gap600"]["arms"][tier]["rows"]
                evicted = self.cases[b, "gap600-eviction"]["arms"][tier]["rows"]
                self.assertEqual(nominal[0], evicted[0])  # no hindsight
                self.assertIsNone(evicted[1]["expiryBeforeSeconds"])
            self.assertEqual(self.events(b, "gap600", "5m"), ["write", "write"])
            self.assertEqual(self.events(b, "gap600", "1h"), ["write", "read"])
            self.assertEqual(self.events(b, "gap600-eviction", "1h"), ["write", "write"])
        sensitivity = {s["pair"]["backend_id"]: s for s in self.report["twoWorldSensitivity"]}
        for b, nominal, eviction in ((A, -7_000_000, 72_000_000), (B, 12_000_000, 16_000_000)):
            self.assertEqual(sensitivity[b]["conditionalRangeNanoUsd"], [nominal, eviction])
            self.assertEqual(sensitivity[b]["nominalDeltaNanoUsd"], nominal)
            self.assertEqual(sensitivity[b]["evictionDeltaNanoUsd"], eviction)
        self.assertEqual(self.report["assumptions"]["physicalCacheResidency"], "unknown")
        self.assertIsNone(self.report["assumptions"]["worldWeights"])
        self.assertFalse(self.report["assumptions"]["sensitivityIsExhaustive"])
        self.assertIn("not-billing", self.report["evidence"])

    def test_expiry_boundaries_and_refresh_are_explicit_world_assumptions(self):
        for b in (A, B):
            for scenario, short, long in (
                ("short-before", "read", "read"), ("short-at", "write", "read"),
                ("long-before", "write", "read"), ("long-at", "write", "write"),
            ):
                for tier, event, ttl in (("5m", short, 300), ("1h", long, 3600)):
                    rows = self.cases[b, scenario]["arms"][tier]["rows"]
                    self.assertEqual([r["cacheEvent"] for r in rows], ["write", event])
                    self.assertEqual(rows[0]["expiryAfterSeconds"], ttl)
                    self.assertEqual(rows[1]["expiryBeforeSeconds"], ttl)
                    self.assertEqual(rows[1]["expiryAfterSeconds"], rows[1]["atSeconds"] + ttl)
            for tier in ("5m", "1h"):
                sliding = self.cases[b, "refresh-sliding"]["arms"][tier]["rows"]
                fixed = self.cases[b, "refresh-fixed"]["arms"][tier]["rows"]
                self.assertEqual(sliding[0], fixed[0])
                self.assertEqual(sliding[1]["cacheEvent"], fixed[1]["cacheEvent"])
                self.assertEqual(sliding[1]["expiryAfterSeconds"], 299 + sliding[0]["expiryAfterSeconds"])
                self.assertEqual(fixed[1]["expiryAfterSeconds"], fixed[0]["expiryAfterSeconds"])
                self.assertEqual(sliding[2]["cacheEvent"], "read")
                self.assertEqual(fixed[2]["cacheEvent"], "write" if tier == "5m" else "read")

    def test_minimum_neutral_and_unsupported_tier_not_zero(self):
        for b, neutral, at_short, at_long in ((A, 24_460_000, 26_528_000, 24_736_000),
                                               (B, 12_492_000, 14_544_000, 17_616_000)):
            self.check_totals(b, "below-minimum", neutral, neutral)
            self.check_totals(b, "at-minimum", at_short, at_long)
            for tier in ("5m", "1h"):
                below = self.cases[b, "below-minimum"]["arms"][tier]
                at_minimum = self.cases[b, "at-minimum"]["arms"][tier]
                self.assertFalse(below["cacheApplicable"])
                self.assertTrue(at_minimum["cacheApplicable"])
                self.assertTrue(all(r["cacheEvent"] == "ordinary_only" for r in below["rows"]))
                self.assertTrue(all(r["expiryAfterSeconds"] is None for r in below["rows"]))
                self.assertEqual(at_minimum["rows"][0]["cacheEvent"], "write")
        case = self.cases[LOCAL, "gap600"]
        self.assertIsNone(case["longMinusShortNanoUsd"])
        for arm in case["arms"].values():
            self.assertEqual(arm, {"status": "unsupported_tier", "cacheApplicable": None,
                                   "totalForecastNanoUsd": None, "rows": []})

    def test_five_disjoint_lanes_and_exact_charges_for_every_virtual_request(self):
        # Independent nano-USD/token rates, already absolute for the pair.
        prices = {A: (10_000, 250, 11_000, 20_000, 2_000),
                  B: (2_000, 4_000, 3_000, 5_000, 8_000)}
        for (b, scenario), case in self.cases.items():
            if b == LOCAL:
                continue
            for tier, arm in case["arms"].items():
                self.assertEqual([r["atSeconds"] for r in arm["rows"]], case["timesSeconds"])
                self.assertEqual(arm["status"], "simulated")
                self.assertEqual(arm["totalForecastNanoUsd"], sum(r["forecastNanoUsd"] for r in arm["rows"]))
                for r in arm["rows"]:
                    lanes = r["lanes"]
                    self.assertEqual(set(lanes), set(LANES))
                    counts = [lanes[k]["tokens"] for k in LANES]
                    s = case["prefixTokens"]
                    expected = {"ordinary_only": [s+100, 0, 0, 0, 500],
                                "read": [100, s, 0, 0, 500],
                                "write": [100, 0, s if tier == "5m" else 0,
                                          s if tier == "1h" else 0, 500]}[r["cacheEvent"]]
                    self.assertEqual(counts, expected)
                    self.assertEqual(sum(counts[:4]), s+100)
                    self.assertEqual(counts[4], case["outputTokens"])
                    for key, n, rate in zip(LANES, counts, prices[b]):
                        self.assertEqual(lanes[key], {"tokens": n, "nanoUsdPerToken": rate,
                                                      "source": "declared", "forecastNanoUsd": n*rate})
                    self.assertEqual(r["forecastNanoUsd"], sum(n*rate for n, rate in zip(counts, prices[b])))
                    self.assertEqual(r["knownSubtotalNanoUsd"], r["forecastNanoUsd"])

    def test_reproducible_strict_cli(self):
        again = invoke()
        self.assertEqual((again.returncode, again.stderr, again.stdout), (0, b"", self.raw))
        invalid = invoke("--unknown")
        self.assertEqual((invalid.returncode, invalid.stdout), (2, b""))
        self.assertIn(b"unrecognized arguments", invalid.stderr)


if __name__ == "__main__":
    unittest.main()
