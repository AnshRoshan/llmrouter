"""Source-only declared attempt timing contract, including actual CLI behavior."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "llmrouter" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from reduce_attempt_latency import reduce, PreflightError, MAX_RECORDS

FIXTURES = Path(__file__).parent / "fixtures"
EXPECTED = FIXTURES / "attempt-latency-expected.synthetic.json"
TIMINGS = FIXTURES / "attempt-latency-timings.synthetic.json"
EXPECTED_SHA = "edead054f177306d47f541e8d5baaf3b01ee92ef9d0a0ca2d257937d3f547009"
TIMINGS_SHA = "2c911a526657dc397f9f64c0f5d0f2ae47a640d8c8f52d6fb98608946cd6669c"


def encode(obj):
    return json.dumps(obj).encode()


def make(expected=None, timings=None, now=100000):
    a = EXPECTED.read_bytes() if expected is None else encode(expected)
    b = json.loads(TIMINGS.read_bytes()) if timings is None else deepcopy(timings)
    b["expected_sha256"] = hashlib.sha256(a).hexdigest()
    return reduce(a, encode(b), now)


def run_cli(expected=EXPECTED, timings=TIMINGS, expected_sha=EXPECTED_SHA,
            timings_sha=TIMINGS_SHA, now=100000):
    return subprocess.run([sys.executable, str(SCRIPTS / "reduce_attempt_latency.py"),
                           "--expected", str(expected), "--expected-sha256", expected_sha,
                           "--timings", str(timings), "--timings-sha256", timings_sha,
                           "--now-ms", str(now)], capture_output=True, text=True, timeout=15)


class TestAttemptLatencyReducer(unittest.TestCase):
    def setUp(self):
        self.expected = json.loads(EXPECTED.read_bytes())
        self.timings = json.loads(TIMINGS.read_bytes())

    def test_actual_cli_known_success_only_nearest_rank_even_tie_and_replay(self):
        result = run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "complete")
        self.assertEqual(report["snapshot"]["rows"], [
            {"model_id": "a-model", "backend_id": "shared", "sample_count": 4, "p50_ms": 1500},
            {"model_id": "b-model", "backend_id": "shared", "sample_count": 4, "p50_ms": 100},
        ])
        self.assertEqual(report["identical_replay_count"], 1)
        self.assertEqual(report["unique_attempt_count"], 11)
        self.assertEqual(report["pair_diagnostics"][1], {
            **report["snapshot"]["rows"][1], "failed": 1, "unknown_outcome": 1,
            "unknown_success_duration": 1,
        })
        self.assertEqual(report["expected_sha256"], EXPECTED_SHA)
        self.assertEqual(report["timings_sha256"], TIMINGS_SHA)
        self.assertEqual(report["snapshot"]["accepted_at_ms"], 99900)
        self.timings["attempts"].reverse()
        self.assertEqual(make(timings=self.timings)["snapshot"], report["snapshot"])

    def test_age_from_window_end_including_late_acceptance_and_zero(self):
        self.assertIsNotNone(make(now=100499)["snapshot"])
        expired = run_cli(now=100500)
        self.assertEqual(expired.returncode, 3, expired.stderr)
        self.assertEqual(json.loads(expired.stdout)["baseline_reasons"], ["expired"])
        self.timings["accepted_at_ms"] = 100500
        self.assertIsNone(make(timings=self.timings, now=100500)["snapshot"])
        for row in self.timings["attempts"]:
            if row["model_id"] == "a-model":
                row["elapsed_ms"] = 0
        self.timings["accepted_at_ms"] = 99900
        self.assertEqual(make(timings=self.timings)["snapshot"]["rows"][0]["p50_ms"], 0)

    def test_partial_unknown_and_larger_grant_are_whole_baseline(self):
        self.timings["attempts"] = [row for row in self.timings["attempts"]
                                    if row["model_id"] == "a-model"]
        report = make(timings=self.timings)
        self.assertIsNone(report["snapshot"])
        self.assertEqual(report["baseline_reasons"], ["insufficient_known_successes"])
        self.assertIsNone(report["pair_diagnostics"][1]["p50_ms"])
        self.assertEqual(report["pair_diagnostics"][1]["sample_count"], 0)
        self.expected["allowed_pairs"].extend(
            {"model_id": "new", "backend_id": f"backend-{i}"} for i in range(15))
        report = make(self.expected, self.timings)
        self.assertEqual(report["authorized_pair_count"], 17)
        self.assertIn("over_pair_cap", report["baseline_reasons"])
        self.assertIsNone(report["snapshot"])
        # Even genuinely complete declared coverage cannot narrow a >16-pair grant.
        self.expected["min_samples"] = 1
        self.timings["attempts"] = [
            {**pair, "attempt_ref": f"distinct-{i}", "completion_ms":99000,
             "elapsed_ms":0, "outcome":"succeeded"}
            for i, pair in enumerate(self.expected["allowed_pairs"])
        ]
        report = make(self.expected, self.timings)
        self.assertEqual(report["baseline_reasons"], ["over_pair_cap"])
        self.assertEqual(report["authorized_pair_count"], 17)
        self.assertEqual(len(report["pair_diagnostics"]), 17)
        self.assertIsNone(report["snapshot"])

    def test_reject_wrong_context_and_window_even_when_expired(self):
        for key, value in (
            ("scope_ref", "f"*64), ("frame_ref", "f"*64), ("source_epoch", "other"),
            ("source_ref", "other"), ("cohort_ref", "other"), ("clock_ref", "other"),
            ("configuration_generation_sha256", "f"*64), ("window_start_ms", 98999),
            ("window_end_ms", 99501), ("measurement_boundary", "cumulative_retry"),
            ("accepted_at_ms", 100501), ("evidence", "verified"),
        ):
            with self.subTest(key=key), self.assertRaises(PreflightError):
                make(timings={**self.timings, key: value}, now=100500)
        with self.assertRaises(PreflightError):
            reduce(EXPECTED.read_bytes(), encode({**self.timings, "expected_sha256": "f"*64}), 100000)

    def test_refuse_contradiction_invalid_row_boundaries_and_numeric_types(self):
        original = self.timings["attempts"]
        for key, val in (
            ("model_id", "c-model"), ("backend_id", "other"), ("outcome", "delivered"),
            ("elapsed_ms", True), ("elapsed_ms", 1.0), ("elapsed_ms", -1),
            ("elapsed_ms", 3600001), ("completion_ms", 99500), ("completion_ms", 98999),
            ("attempt_ref", "x"*65), ("model_id", "\ud800"), ("extra", "unrecognized"),
        ):
            with self.subTest(key=key), self.assertRaises(PreflightError):
                make(timings={**self.timings, "attempts": [{**original[0], key: val}]}, now=100500)
        with self.assertRaises(PreflightError):
            make(timings={**self.timings, "attempts": [original[0], {**original[0], "elapsed_ms": 1}]})
        with self.assertRaises(PreflightError):
            make(timings={**self.timings, "attempts": [original[0]]*(MAX_RECORDS + 1)})
        with self.assertRaises(PreflightError):
            make(expected={**self.expected, "allowed_pairs": self.expected["allowed_pairs"]*2})
        with self.assertRaises(PreflightError):
            make(expected={**self.expected, "max_age_ms": False})
        with self.assertRaises(PreflightError):
            make(expected={**self.expected, "max_window_ms": 499})

    def test_actual_cli_bad_pin_and_duplicate_decoded_key_no_stdout(self):
        for result in (run_cli(timings_sha="f"*64), run_cli(expected_sha="f"*64)):
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
        with tempfile.TemporaryDirectory() as tmp:
            raw = EXPECTED.read_bytes().replace(b'"schema":', b'"s\\u0063hema":"duplicate","schema":', 1)
            path = Path(tmp) / "expected.json"
            path.write_bytes(raw)
            result = run_cli(expected=path, expected_sha=hashlib.sha256(raw).hexdigest())
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertIn("duplicate decoded JSON field", result.stderr)
