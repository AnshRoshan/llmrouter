"""Actual no-site-packages diagnostic entrypoint against separate hand ledger."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "eval" / "trials" / "cache_cost.py"
ORACLE = ROOT / "tests" / "fixtures" / "cache-cost-oracle-v1.json"
LANES = ("ordinaryInput", "cacheRead", "cacheWrite5m", "cacheWrite1h", "output")
DELTAS = ("firstRequestDeltaNanoUsd", "firstPrefixDeltaNanoUsd",
          "followingPerCallSavingNanoUsd", "wholeTaskDeltaNanoUsd")


def cli(*args):
    return subprocess.run([sys.executable, "-ISB", str(SCRIPT), *args], capture_output=True,
                          encoding="utf-8", timeout=30)


class TestCacheCostTrial(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = cli("--json")
        if result.returncode:
            raise RuntimeError(result.stderr)
        cls.raw = result.stdout
        cls.report = json.loads(result.stdout)
        cls.scenarios = cls.report["scenarios"]
        cls.oracle = json.loads(ORACLE.read_text(encoding="utf-8"))

    def row(self, name, backend):
        return self.scenarios[name]["candidates"][backend]

    def test_independent_numeric_anchors(self):
        for name, backend, tokens, first, prefix, future, task, deltas in self.oracle["anchors"]:
            with self.subTest(scenario=name, backend=backend):
                row = self.row(name, backend)
                self.assertEqual([row["first"]["lanes"][k]["tokens"] for k in LANES], tokens)
                self.assertEqual(row["first"]["forecastNanoUsd"], first)
                self.assertEqual(row["firstPrefixForecastNanoUsd"], prefix)
                self.assertEqual(row["followingPerCall"]["forecastNanoUsd"], future)
                self.assertEqual(row["wholeTaskForecastNanoUsd"], task)
                self.assertEqual([row["vsStay"][k] for k in DELTAS], deltas)

    def test_every_candidate_partitions_full_prompt_and_uses_independent_rates(self):
        cases = self.report["workload"]["scenarios"]
        for name, scenario in self.scenarios.items():
            with self.subTest(scenario=name):
                self.assertEqual(list(sorted(scenario["candidates"])), list(sorted(cases[name]["plans"])))
                self.assertEqual({(p["model_id"], p["backend_id"]) for p in scenario["eligiblePairs"]},
                                 {("fixture-model", b) for b in cases[name]["plans"]})
            for backend, row in scenario["candidates"].items():
                self.assertEqual(row["pair"], {"model_id": "fixture-model", "backend_id": backend})
                for stage in ("first", "followingPerCall"):
                    lanes = row[stage]["lanes"]
                    self.assertEqual(sum(lanes[k]["tokens"] for k in LANES[:4]), row["inputTokens"])
                    self.assertEqual(lanes["output"]["tokens"], row["assumedOutputTokens"])
                    self.assertLessEqual(sum(lanes[k]["tokens"] for k in LANES[1:4]), row["prefixTokens"])
                    expected_charges = []
                    unknown = cases[name]["plans"][backend].get("unknownRate")
                    for k, rate in zip(LANES, self.oracle["laneRates"][backend]):
                        if k == unknown:
                            rate = None
                        lane = lanes[k]
                        self.assertEqual(lane["nanoUsdPerToken"], rate)
                        self.assertEqual(lane["source"], "unknown" if rate is None else
                                         "inferred" if backend == "legacy" else "declared")
                        expected = 0 if lane["tokens"] == 0 else (
                            None if rate is None else rate * lane["tokens"])
                        self.assertEqual(lane["forecastNanoUsd"], expected)
                        expected_charges.append(expected)
                    known = sum(c for c in expected_charges if c is not None)
                    self.assertEqual(row[stage]["knownSubtotalNanoUsd"], known)
                    self.assertEqual(row[stage]["forecastNanoUsd"], None if None in expected_charges else known)

    def test_anchor_lanes_match_python_sdk_cost_formula(self):
        # Synthetic disjoint normalized counts, not actual gateway observations.
        trial = runpy.run_path(str(SCRIPT))
        from llmrouter import Usage
        from llmrouter.fleet_config import parse_fleet
        work = self.report["workload"]
        prices, _ = parse_fleet(work["fleet"])
        stamp = trial["datetime"].fromisoformat(work["atUtc"])
        factors = {b["backend_id"]: b["cost_factor"] for b in work["fleet"]["backends"]}
        for name, backend, tokens, first, *_ in self.oracle["anchors"]:
            if work["scenarios"][name]["plans"][backend].get("unknownRate") is not None:
                continue  # A missing diagnostic rate is NOT a valid partial v2 tariff.
            card, factor = prices.pair_price("fixture-model", backend, factors[backend])
            ordinary, read, short, long, out = tokens
            usage = Usage(input_tokens=ordinary, cache_read_tokens=read, output_tokens=out,
                          cache_write_tokens=short + long, cache_write_1h_tokens=long,
                          cache_miss_tokens=999999)
            self.assertAlmostEqual(card.usage_cost(usage, stamp) * factor, first / 1e9)
            self.assertEqual(usage.total_input_tokens, sum(tokens[:4]))

    def test_unknown_and_zero_are_distinct(self):
        called, unused = (self.row(n, "A") for n in ("unknown-paid-write", "unknown-unused-write"))
        self.assertEqual(called["first"]["knownSubtotalNanoUsd"], 90000000)
        self.assertIsNone(called["first"]["lanes"]["cacheWrite5m"]["forecastNanoUsd"])
        self.assertIsNone(unused["first"]["lanes"]["cacheWrite5m"]["nanoUsdPerToken"])
        self.assertEqual(unused["first"]["lanes"]["cacheWrite5m"]["forecastNanoUsd"], 0)
        zero = self.row("explicit-zero-input", "zero-input")["first"]["lanes"]["ordinaryInput"]
        self.assertEqual(zero, {"tokens": 10000, "nanoUsdPerToken": 0, "source": "declared",
                                "forecastNanoUsd": 0})
        for name, plan in (("unknown-reuse", 0), ("unknown-reuse-optimistic", 100000)):
            evidence = self.row(name, "A")["cacheEvidence"]
            self.assertIsNone(evidence["matching"])
            self.assertEqual(evidence["source"], "unknown")
            self.assertEqual(evidence["planningAssumption"], plan)
        expired = self.row("return-expired", "A")["cacheEvidence"]
        self.assertEqual((expired["source"], expired["matching"]), ("inferred", 0))
        self.assertFalse(self.row("below-minimum", "A")["cacheEligible"])

    def test_retries_and_ineligible_counterfactual(self):
        known, unknown = (self.row(n, "B") for n in ("retry-known", "retry-unknown"))
        for row in (known, unknown):
            self.assertEqual(row["expectedSuccessfulCalls"], 1)
            self.assertEqual(row["expectedAttempts"], 2)
            self.assertEqual(row["extraFailedAttempt"]["outcome"], "assumed-failed")
            self.assertEqual(row["first"]["forecastNanoUsd"], 215000000)
        self.assertEqual(known["extraFailedAttempt"]["forecastNanoUsd"], 20000000)
        self.assertIsNone(unknown["wholeTaskForecastNanoUsd"])
        self.assertIsNone(unknown["extraFailedAttempt"]["lanes"])
        for name in ("ineligible-stay", "empty-eligible"):
            self.assertEqual(self.scenarios[name]["requestedStayBackend"], "A")
            self.assertIsNone(self.scenarios[name]["eligibleStayPair"])
            self.assertNotIn("A", self.scenarios[name]["candidates"])
        self.assertEqual(self.scenarios["empty-eligible"]["candidates"], {})

    def test_actual_unchanged_scorer_and_double_counting_control(self):
        actual = self.report["legacyHeuristicsNotBills"]["actualPythonScorer"]
        self.assertEqual((actual["prefixTokens"], actual["inputTokens"], actual["estimatedOutputTokens"]),
                         (100000, 110000, 500))
        self.assertEqual(actual["selectedPair"], {"model_id": "fixture-model", "backend_id": "A"})
        scored = {c["backend_id"]: c for c in actual["candidates"]}
        self.assertEqual(set(scored), {"A", "B"})
        self.assertEqual(scored["A"]["separateSwitchPenaltyUsd"], 0)
        self.assertAlmostEqual(scored["B"]["separateSwitchPenaltyUsd"], .125)
        control = self.report["legacyHeuristicsNotBills"]["coldAHelperControl"]
        for field, expected in (("estimatedTurnUsd", .390), ("absolutePrefixWriteUsd", .375),
                                ("incorrectIfAddedUsd", .765), ("ordinaryPrefixUsdAlreadyInTurn", .300)):
            self.assertAlmostEqual(control[field], expected)
        self.assertAlmostEqual(control["incorrectIfAddedUsd"] - control["ordinaryPrefixUsdAlreadyInTurn"],
                               self.row("cold", "A")["first"]["forecastNanoUsd"] / 1e9)

    def test_inconsistent_counts_and_tiers_are_refused(self):
        trial = runpy.run_path(str(SCRIPT))
        from llmrouter import CacheSemantics
        mixed = CacheSemantics(ttl_options=("5m", "1h"), supports_mixed_ttl=True)
        short = CacheSemantics()
        one_hour = CacheSemantics(ttl_options=("1h",))
        for args in ((1000, 900, 0, 0, 0, True, mixed),
                     (1000, 1100, 0, 1000, 0, True, mixed),
                     (100000, 110000, 1, 60000, 40001, True, mixed),
                     (100000, 110000, 1, 0, 50000, True, short),
                     (100000, 110000, 1, 0, 0, True, one_hour),
                     (100000, 110000, 1, 0, 1, False, mixed),
                     (100000, 110000, 1, True, 0, True, mixed),
                     (100000, 110000, -1, 0, 0, True, mixed)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                trial["partition"](*args)

    def test_cli_determinism_and_no_arbitrary_input(self):
        again = cli("--json")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(again.stdout, self.raw)
        text = cli()
        self.assertEqual(text.returncode, 0)
        self.assertIn("Hypothetical token costs", text.stdout)
        self.assertIn("not a bill", text.stdout)
        failed = cli("--workload", "other.json")
        self.assertEqual(failed.returncode, 2)
        self.assertEqual(failed.stdout, "")


if __name__ == "__main__":
    unittest.main()
