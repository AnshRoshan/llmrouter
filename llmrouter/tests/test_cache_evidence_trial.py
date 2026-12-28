"""Prompt-free synthetic evidence diagnostics and the current EWMA baseline."""

from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from llmrouter import (
    BackendRegistry, BackendSpec, Constraints, Message, PriceCard,
    PriceRegistry, Router, RoutingRequest, WorkloadClass,
)
from llmrouter.adapters import Usage


SCRIPT = Path(__file__).resolve().parents[1] / "eval/trials/cache_evidence.py"
spec = importlib.util.spec_from_file_location("cache_evidence_trial", SCRIPT)
trial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trial)


def _change(fixture, key, value, sample=None):
    target = fixture if sample is None else fixture["samples"][sample]
    target[key] = value
    return fixture


class TestCacheEvidenceDiagnostic(unittest.TestCase):
    def test_documented_example_has_distinct_freshness_and_source(self):
        proc = subprocess.run(
            [sys.executable, "-IB", str(SCRIPT)],
            text=True, capture_output=True, check=True, timeout=15,
        )
        report = json.loads(proc.stdout)
        self.assertEqual(report, trial.diagnose(trial.demonstration()))
        self.assertEqual(report["version"], 1)
        self.assertTrue(report["diagnosticOnly"])
        self.assertEqual(report["mode"], "synthetic")
        rows = {row["pair"][1]: row for row in report["pairs"]}
        for backend, kind, status, count in (
            ("declared", "host_declared_residency", "fresh", 3072),
            ("estimated", "estimate", "fresh", 2048),
            ("zero", "host_declared_residency", "fresh", 0),
            ("expired", "host_declared_residency", "expired", None),
            ("missing", None, "missing", None),
        ):
            self.assertEqual(rows[backend]["kind"], kind)
            self.assertEqual(rows[backend]["status"], status)
            self.assertEqual(rows[backend]["matchingPrefixTokens"], count)
            self.assertEqual(rows[backend]["eligiblePrefixTokens"],
                             4096 if count is not None else None)

    def run_fixture(self, content):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "fixture.json"
            path.write_bytes(content)
            return subprocess.run(
                [sys.executable, "-IB", str(SCRIPT), "--fixture", str(path)],
                text=True, capture_output=True, check=False, timeout=15,
            )

    def test_cli_custom_fixture_and_exact_byte_boundary(self):
        fixture = {
            "version": 1, "mode": "synthetic", "frame": "custom",
            "clockMs": 1000, "maxAgeMs": 125,
            "authorizedPairs": [["model", "b"], ["model", "a"]],
            "samples": [{
                "frame": "custom", "pair": ["model", "a"], "kind": "estimate",
                "sampledAtMs": 950, "eligiblePrefixTokens": 1024,
                "matchingPrefixTokens": 256,
            }],
        }
        payload = json.dumps(fixture).encode("utf-8")
        at_limit = payload.ljust(trial.MAX_FIXTURE_BYTES, b" ")
        small, boundary = self.run_fixture(payload), self.run_fixture(at_limit)
        for proc in (small, boundary):
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stderr, "")
            self.assertEqual(json.loads(proc.stdout), trial.diagnose(fixture))
        self.assertEqual(small.stdout, boundary.stdout)
        report = json.loads(small.stdout)
        self.assertEqual(report["frame"], "custom")
        self.assertEqual(report["pairs"][0]["matchingPrefixTokens"], 256)
        self.assertEqual(report["pairs"][1]["matchingPrefixTokens"], None)

    def test_cli_rejects_invalid_input_without_stdout_or_trace(self):
        valid = json.dumps(trial.demonstration()).encode("utf-8")
        examples = (
            valid.replace(b'"synthetic"', b'"live"', 1),
            valid.replace(b'"version": 1', b'"version": 1, "version": 1', 1),
            valid.replace(b'"matchingPrefixTokens": 3072',
                          b'"matchingPrefixTokens": 3072, "matchingPrefixTokens": 0', 1),
            valid.replace(b'"matchingPrefixTokens": 3072', b'"matchingPrefixTokens": NaN', 1),
            valid.ljust(trial.MAX_FIXTURE_BYTES + 1, b" "),
            b"{" + b"\xff",
            b"[" * 2000 + b"]" * 2000,
            b"not-json",
        )
        for index, payload in enumerate(examples):
            with self.subTest(case=index):
                proc = self.run_fixture(payload)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(proc.stdout, "")
                self.assertEqual(proc.stderr, "cache evidence: invalid synthetic fixture\n")

    def test_expiry_boundary_and_deterministic_pair_order(self):
        data = trial.demonstration()
        baseline = trial.diagnose(data)
        data["authorizedPairs"].reverse()
        data["samples"].reverse()
        self.assertEqual(trial.diagnose(data), baseline)

        data["clockMs"] -= 1
        data["samples"] = [
            row for row in data["samples"] if row["sampledAtMs"] <= data["clockMs"]
        ]
        row = next(r for r in trial.diagnose(data)["pairs"] if r["pair"][1] == "expired")
        self.assertEqual((row["ageMs"], row["status"], row["matchingPrefixTokens"]),
                         (499, "fresh", 4096))
        data["clockMs"] += 1
        row = next(r for r in trial.diagnose(data)["pairs"] if r["pair"][1] == "expired")
        self.assertEqual((row["ageMs"], row["status"], row["matchingPrefixTokens"]),
                         (500, "expired", None))

    def test_wrong_frame_pair_and_duplicate_samples_are_rejected(self):
        for key, value in (
            ("frame", "other-frame"),
            ("pair", ["another-model", "declared"]),
            ("pair", ["fixture-model", "not-authorized"]),
            ("pair", ["fixture-model", "estimated"]),
            ("pair", ["fixture-model"]),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                trial.diagnose(_change(trial.demonstration(), key, value, 0))
        data = trial.demonstration()
        data["authorizedPairs"].append(data["authorizedPairs"][0])
        with self.assertRaises(ValueError):
            trial.diagnose(data)

    def test_bounds_bad_versions_and_noncanonical_fields(self):
        for key, value in (
            ("mode", "live"), ("version", True), ("version", 2),
            ("clockMs", -1), ("clockMs", 1 << 53), ("clockMs", float("nan")),
            ("maxAgeMs", 0), ("maxAgeMs", trial.MAX_AGE_MS + 1),
            ("frame", "x" * 65), ("frame", "ignored extra content"),
            ("authorizedPairs", [["model", f"b{i}"] for i in range(trial.MAX_PAIRS + 1)]),
            ("samples", trial.demonstration()["samples"] * 5),
            ("prompt", "not accepted"),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                trial.diagnose(_change(trial.demonstration(), key, value))
        for key, value in (
            ("sampledAtMs", 10_001), ("sampledAtMs", False),
            ("eligiblePrefixTokens", 0), ("eligiblePrefixTokens", trial.MAX_TOKENS + 1),
            ("matchingPrefixTokens", -1), ("matchingPrefixTokens", 4097),
            ("matchingPrefixTokens", True), ("matchingPrefixTokens", float("inf")),
            ("kind", "actual_bill"), ("blockKey", "not accepted"),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                trial.diagnose(_change(trial.demonstration(), key, value, 0))

    def test_empty_eligibility_never_adds_pair_or_sample(self):
        data = trial.demonstration()
        data["authorizedPairs"] = []
        with self.assertRaises(ValueError):
            trial.diagnose(data)
        data["samples"] = []
        self.assertEqual(trial.diagnose(data)["pairs"], [])


class TestHistoricalCacheEstimate(unittest.TestCase):
    def test_legacy_historical_hit_rate_overrides_long_expected_gap_not_evidence(self):
        # The legacy prediction + usage path has no current residency input.
        # This test documents that baseline, not an actual cache eviction.
        model = "fixture-model"
        a, b = (model, "a"), (model, "b")
        router = Router(
            PriceRegistry({model: PriceCard(
                model, 4., 4., quality_prior={"chat": .8}, p50_latency_ms=100,
            )}),
            BackendRegistry([
                BackendSpec(pair[1], models=(model,), base_url="https://fixture.invalid")
                for pair in (a, b)
            ]),
        )
        stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)

        def request(gap, pairs, session):
            return RoutingRequest(
                (Message("system", "stable prefix " * 1200), Message("user", "fixture")),
                workload=WorkloadClass.CHAT, session_id=session,
                constraints=Constraints(allowed_pairs=frozenset(pairs)),
                expected_gap_s=gap, expected_turns=5,
            )

        for _ in range(2):
            req = request(30, [a], "previous")
            router.note_decision(req, router.decide(req, at_utc=stamp))
            router.note_usage(req, Usage(cache_read_tokens=4000, cache_miss_tokens=0))

        old = request(1800, [a, b], "previous")
        fresh = request(1800, [a, b], "new")
        historical = {c.backend_id: c for c in router.decide(old, at_utc=stamp).candidates}
        unobserved = {c.backend_id: c for c in router.decide(fresh, at_utc=stamp).candidates}
        self.assertEqual(set(historical), {"a", "b"})
        self.assertEqual(set(unobserved), {"a", "b"})
        self.assertIn("hit_rate=1.00", historical["a"].reasons)
        self.assertIn("hit_rate=0.15", historical["b"].reasons)
        self.assertIn("hit_rate=0.15", unobserved["a"].reasons)
        self.assertLess(historical["a"].cost_usd, unobserved["a"].cost_usd)
