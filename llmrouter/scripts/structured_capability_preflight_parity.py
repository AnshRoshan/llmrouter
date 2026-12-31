"""Synthetic proof that both actual CLI evaluators respect the offline subset.

No structured request, gateway, provider, or authentication call is made.
Build the Node package and install the Python package before running.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "integrations/fixtures"
PREFLIGHT = ROOT / "llmrouter/scripts/structured_capability_preflight.py"
FLEET = ROOT / "integrations/litellm/tests/fixtures/local-fleet.json"
GENERATION = "a108baeb29749e50bae8bf860ff33183811873b63d4c00a482c183dd473ed8bb"
PINS = (
    "5b93af48a97c814bb3d200d97bdb427fa7f454f057506042e87c00ee39ba912f",
    "cfbdbcec517882fc2eb876d7735ba30993ffee9ee449d2dd4fbc56a7450bd02a",
)
AT = "2026-01-15T00:00:00Z"


def call(args):
    return subprocess.run(args, cwd=ROOT, capture_output=True, timeout=30, check=True).stdout.decode("utf-8")


def preflight(required):
    raw = call([sys.executable, "-ISB", str(PREFLIGHT),
                "--manifest", str(FIXTURE / "structured-capabilities.synthetic.json"),
                "--manifest-sha256", PINS[0],
                "--pair-snapshot", str(FIXTURE / "structured-pairs.synthetic.json"),
                "--pair-snapshot-sha256", PINS[1],
                "--expected-generation-sha256", GENERATION,
                "--at", AT, "--require", required])
    return json.loads(raw)["candidate_pairs"]


def pair(backend):
    return {"model_id": "fixture-chat", "backend_id": backend}


def case(allowed, winner, expected_candidates, identifier):
    return {
        "prompt": "Invented compatibility planning check",
        "workload": "chat",
        "session_id": identifier,
        "constraints": {"allowed_pairs": allowed},
        "expected_model": "fixture-chat",
        "expected_backend": winner,
        "expected_candidate_pairs": expected_candidates,
    }


def main():
    expected_a, expected_b = pair("local-primary"), pair("local-alternate")
    object_pairs, schema_pairs = preflight("json_object"), preflight("json_schema_passthrough")
    # Independent literal anchors: never derive the expected answers from
    # the compiler output or from the engine's selected route.
    if object_pairs != [expected_a] or schema_pairs != [expected_b]:
        raise ValueError("fixture preflight compatibility differs from review")
    cases = [
        case([expected_a, expected_b], "local-primary", [expected_a, expected_b], "full"),
        case(object_pairs, "local-primary", [expected_a], "object"),
        case(schema_pairs, "local-alternate", [expected_b], "schema"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "case.jsonl"
        path.write_text("".join(json.dumps(c) + "\n" for c in cases), encoding="utf-8")
        tails = []
        for command in ([sys.executable, "-B", "-m", "llmrouter"],
                        ["node", str(ROOT / "npm/llmrouter/dist/cli.js")]):
            raw = call([*command, "eval", "--data", str(path), "--fleet-config", str(FLEET),
                        "--ci", "--fail-on-misroute", "--json"])
            report, end = json.JSONDecoder().raw_decode(raw)
            gate = json.loads(raw[end:].strip())
            if (report["cases"] != 3 or report["routed"] != 3 or report["unroutable"]
                    or report["pair_violations"] or report["misroutes"]
                    or gate != {"gate": "passed"}):
                raise ValueError("actual CLI candidate subset proof failed")
            for metric in ("decision_p50_ms", "decision_p95_ms"):
                del report[metric]
            tails.append(report)
        if tails[0] != tails[1]:
            raise ValueError("actual CLI non-timing metrics differ")
    print("structured capability preflight parity: 3 synthetic exact-pair decisions across both CLIs PASS")


if __name__ == "__main__":
    main()
