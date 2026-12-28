"""Manual cross-runtime fleet eval proof; build Node and install Python first."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
FLEET = ROOT / "docs/fleet-config.v2.example.json"
CASES = ROOT / "llmrouter/eval/v0/cases-fleet-v2.jsonl"
DEFAULT = ROOT / "llmrouter/eval/v0/cases.jsonl"
OLD_BASELINE = ROOT / "llmrouter/eval/v0/baseline.json"
CLI = {
    "python": [sys.executable, "-B", "-m", "llmrouter"],
    "node": ["node", str(ROOT / "npm/llmrouter/dist/cli.js")],
}


def run(runtime, *args, status=0):
    p = subprocess.run([*CLI[runtime], "eval", *map(str, args)], cwd=ROOT,
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == status, (runtime, p.returncode, p.stderr)
    return p


def report_and_gate(out):
    if out.startswith("baseline written -> "):
        out = out.split("\n", 1)[1]
    report, end = json.JSONDecoder().raw_decode(out.lstrip())
    gate = json.loads(out.lstrip()[end:])
    return {k: v for k, v in report.items() if k not in ("decision_p50_ms", "decision_p95_ms")}, gate


def main():
    digest = hashlib.sha256(FLEET.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory() as path:
        root = Path(path)
        results = {}
        for runtime in CLI:
            baseline = root / f"{runtime}.json"
            result, gate = report_and_gate(run(
                runtime, "--data", CASES, "--fleet-config", FLEET, "--ci", "--json",
                "--write-baseline", baseline, "--fail-on-misroute",
            ).stdout)
            assert gate == {"gate": "passed"} and result["fleet_config_sha256"] == digest
            assert result["est_cost_usd"] == .01911 and result["pair_violations"] == []
            results[runtime] = (baseline, result)
        assert results["python"][1] == results["node"][1]
        same, changed = root / "same.json", root / "changed.json"
        same.write_bytes(FLEET.read_bytes())
        changed.write_bytes(FLEET.read_bytes() + b"\n")
        for reader, writer in (("python", "node"), ("node", "python")):
            baseline, expected = results[writer]
            before = baseline.read_bytes()
            result, gate = report_and_gate(run(reader, "--data", CASES, "--fleet-config", same,
                                               "--baseline", baseline, "--ci", "--json").stdout)
            assert result == expected and gate == {"gate": "passed"}
            for args in (("--data", CASES, "--fleet-config", changed), ("--data", DEFAULT)):
                failed = run(reader, *args, "--baseline", baseline, "--write-baseline", baseline,
                             "--ci", "--json", status=2)
                assert not failed.stdout and "baseline fleet scope" in failed.stderr
                assert baseline.read_bytes() == before
            scoped = run(reader, "--data", CASES, "--fleet-config", FLEET, "--baseline",
                         OLD_BASELINE, "--ci", "--json", status=2)
            assert not scoped.stdout and "baseline fleet scope" in scoped.stderr
            short_flag = run(reader, "--data", DEFAULT, "--fleet-conf", FLEET, "--ci", "--json", status=2)
            assert not short_flag.stdout and short_flag.stderr
    print("Fleet eval parity passed: 4 cases, digest & costs, cross-written baselines and scope gates.")


if __name__ == "__main__":
    main()
