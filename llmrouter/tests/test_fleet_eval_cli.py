"""Offline custom fleet CLI gates using invented local inputs only."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
FLEET = ROOT / "docs/fleet-config.v2.example.json"
CASES = ROOT / "llmrouter/eval/v0/cases-fleet-v2.jsonl"
DEFAULT = ROOT / "llmrouter/eval/v0/cases.jsonl"
DEFAULT_BASELINE = ROOT / "llmrouter/eval/v0/baseline.json"


def docs(text):
    if text.startswith("baseline written -> "):
        text = text.split("\n", 1)[1]
    decoder, result = json.JSONDecoder(), []
    while text.strip():
        doc, end = decoder.raw_decode(text.lstrip())
        result.append(doc)
        text = text.lstrip()[end:]
    return result


class FleetEvalCli(unittest.TestCase):
    def run_eval(self, *args, status=0):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "llmrouter", "eval", *map(str, args)],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, status, proc.stderr + proc.stdout[:300])
        return proc

    def test_fictional_tariff_gate_and_legacy_report(self):
        report, gate = docs(self.run_eval("--fleet-config", FLEET, "--data", CASES,
                                          "--ci", "--json", "--fail-on-misroute").stdout)
        self.assertEqual(gate, {"gate": "passed"})
        self.assertEqual(report["fleet_config_sha256"], hashlib.sha256(FLEET.read_bytes()).hexdigest())
        self.assertEqual((report["routed"], report["avg_quality"]), (4, .825))
        self.assertEqual(report["pair_violations"], [])
        self.assertEqual(report["misroutes"], [])
        self.assertEqual((report["est_cost_usd"], report["est_cost_frontier_baseline_usd"],
                          report["savings_vs_frontier_pct"]), (.01911, .01411, -35.44))
        legacy, gate = docs(self.run_eval("--data", DEFAULT, "--baseline", DEFAULT_BASELINE,
                                          "--ci", "--json").stdout)
        self.assertEqual(gate, {"gate": "passed"})
        self.assertEqual(set(legacy), set(json.loads(DEFAULT_BASELINE.read_text(encoding="utf-8"))))
        self.assertNotIn("fleet_config_sha256", legacy)

        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory) / "cases.jsonl"
            rows = [json.loads(line) for line in CASES.read_text(encoding="utf-8").splitlines()
                    if line and not line.startswith("#")]
            rows[0]["expected_backend"] = "cloud-region-b"
            rows[0]["expected_candidate_pairs"] = [rows[0]["expected_candidate_pairs"][1]]
            bad.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
            report, gate = docs(self.run_eval("--fleet-config", FLEET, "--data", bad,
                                               "--ci", "--json", status=1).stdout)
            self.assertEqual(len(report["pair_violations"]), 2)
            self.assertEqual(gate["gate"], "failed")

    def test_scoped_baseline_preflight_and_exact_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            baseline = root / "baseline.json"
            self.run_eval("--fleet-config", FLEET, "--data", CASES, "--write-baseline", baseline)
            original = baseline.read_bytes()
            same = root / "same.json"
            same.write_bytes(FLEET.read_bytes())
            _, gate = docs(self.run_eval(f"--fleet-config={same}", "--data", CASES,
                                          "--ci", "--json", "--baseline", baseline).stdout)
            self.assertEqual(gate, {"gate": "passed"})
            same.write_bytes(FLEET.read_bytes() + b"\n")
            for options in (("--fleet-config", same, "--data", CASES), ("--data", DEFAULT)):
                proc = self.run_eval(*options, "--ci", "--json", "--baseline", baseline,
                                     "--write-baseline", baseline, status=2)
                self.assertEqual(proc.stdout, "")
                self.assertIn("baseline fleet scope", proc.stderr)
                self.assertEqual(baseline.read_bytes(), original)
            unscoped = root / "old.json"
            unscoped.write_bytes(DEFAULT_BASELINE.read_bytes())
            proc = self.run_eval("--fleet-config", FLEET, "--data", CASES, "--ci", "--json",
                                 "--baseline", unscoped, "--write-baseline", unscoped, status=2)
            self.assertEqual(proc.stdout, "")
            self.assertEqual(unscoped.read_bytes(), DEFAULT_BASELINE.read_bytes())
            for raw in (
                json.dumps({"fleet_config_sha256": hashlib.sha256(FLEET.read_bytes()).hexdigest()}).encode(),
                original.replace(b'"fleet_config_sha256":', b'"fleet_config_sha256":"wrong","fleet_config_sha256":'),
                b"null", b"not-json",
            ):
                baseline.write_bytes(raw)
                proc = self.run_eval("--fleet-config", FLEET, "--data", CASES, "--ci",
                                     "--baseline", baseline, "--write-baseline", baseline, status=2)
                self.assertEqual(proc.stdout, "")
                self.assertIn("cannot read baseline", proc.stderr)
                self.assertEqual(baseline.read_bytes(), raw)

    def test_invalid_fleet_never_silently_runs_bundled(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = Path(directory) / "invalid.json"
            bad.write_text('{"schema":"unknown"}', encoding="utf-8")
            for args in (
                ("--fleet-conf", FLEET), ("--fleet", FLEET),
                ("--fleet-config", bad), ("--fleet-config",),
                ("--fleet-config=",), ("--fleet-config", FLEET, "--fleet-config", FLEET),
                ("--fleet-config", FLEET, "--baseline="),
            ):
                proc = self.run_eval("--data", DEFAULT, "--ci", "--json", *args, status=2)
                self.assertEqual(proc.stdout, "")
                self.assertTrue(proc.stderr)
