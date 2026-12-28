"""Matched synthetic fleet-v2 decisions using the actual Python and Node SDKs.

From a checkout after `npm run build` in npm/llmrouter, run
`python -B llmrouter/scripts/pair_tariff_parity.py`. No provider calls, network,
credentials, real prices, billing receipts, learned state, or savings claims.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
NODE = ROOT / "npm" / "llmrouter"
# Always compare the checkout, not an ambient installed Python package.
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))
from llmrouter import Router, RoutingRequest  # noqa: E402
from llmrouter.fleet_config import parse_fleet  # noqa: E402

TOLERANCE = 1e-10
NODE_PROBE = """
import { parseFleet, PolicyEngine, RoutingRequest } from './dist/index.js';
import { readFileSync } from 'node:fs';
const { fleet, requests } = JSON.parse(readFileSync(0, 'utf8'));
console.log(JSON.stringify(requests.map(request => {
  const { prices, backends } = parseFleet(fleet);
  return new PolicyEngine(prices, backends)
    .decide(RoutingRequest.fromPayload(request), 100, null, false).toPayload();
})));
"""


def fixture():
    fleet = json.loads((ROOT / "docs" / "fleet-config.example.json").read_text(encoding="utf-8"))
    fleet["schema"] = "llmrouter-fleet-v2"
    fleet["backends"][0]["cost_factor"] = 19
    fleet["backends"].append({**fleet["backends"][0], "backend_id": "cloud-region-b", "cost_factor": 2})
    model = fleet["models"][0]["model_id"]
    a, b = "cloud-region-a", "cloud-region-b"
    fleet["pair_tariffs"] = [{
        "model_id": model, "backend_id": a, "input_per_mtok": 0, "output_per_mtok": 2,
        "cache_read_per_mtok": 3, "cache_write_5m_per_mtok": 4, "cache_write_1h_per_mtok": 8,
    }]
    requests = []
    for gap in (30, 330):
        for system_chars in (0, 200_000):
            for cap in (None, .005, 0):
                for allowed in ((a, b), (b,), (a,)):
                    messages = ([{"role": "system", "content": "s" * system_chars}] if system_chars else [])
                    messages.append({"role": "user", "content": "xxxx"})
                    requests.append({
                        "messages": messages, "session_id": "synthetic", "workload": "chat",
                        "expected_gap_s": gap, "expected_turns": 5,
                        "constraints": {
                            "allowed_pairs": [{"model_id": model, "backend_id": key} for key in allowed],
                            "max_cost_usd": cap, "budget_remaining_usd": 0,
                        },
                    })
    return fleet, requests


def check(condition: bool, case: int, field: str) -> None:
    if not condition:
        raise RuntimeError(f"pair tariff parity: case {case}, mismatch in {field}")


def compare(case: int, py: dict, ts: dict) -> None:
    for field in ("model_id", "backend_id", "ttl_by_segment", "stranded", "switched"):
        check(py[field] == ts[field], case, field)
    check(len(py["candidates"]) == len(ts["candidates"]), case, "candidate count")
    for i, (left, right) in enumerate(zip(py["candidates"], ts["candidates"]), 1):
        for field in ("model_id", "backend_id"):
            check(left[field] == right[field], case, f"candidate {i} {field}")
        for field in ("score", "cost_usd", "switch_cost_usd", "quality", "latency_ms", "affinity"):
            check(math.isfinite(left[field]) and math.isfinite(right[field]) and math.isclose(
                left[field], right[field], abs_tol=TOLERANCE, rel_tol=TOLERANCE,
            ), case, f"candidate {i} {field}")
        marker = "price_source=pair_tariff"
        check((marker in left["reasons"]) == (marker in right["reasons"]), case,
              f"candidate {i} price source")


def main() -> None:
    if not (NODE / "dist" / "index.js").is_file():
        raise SystemExit("Build the checkout's Node SDK first: cd npm/llmrouter && npm run build")
    fleet, requests = fixture()
    node = subprocess.run(
        ["node", "--input-type=module", "-e", NODE_PROBE], cwd=NODE,
        input=json.dumps({"fleet": fleet, "requests": requests}),
        encoding="utf-8", capture_output=True, check=True, timeout=60,
    )
    ts = json.loads(node.stdout)
    check(len(ts) == len(requests) == 36, 0, "cohort size")
    for case, (request, actual) in enumerate(zip(requests, ts), 1):
        prices, backends = parse_fleet(fleet)
        # A fresh session-free engine for each shared request, as in Node.
        py = Router(prices, backends).engine_decide(RoutingRequest.from_payload(request), None).to_payload()
        compare(case, py, actual)
    print(f"pair tariff parity: {len(requests)} matched synthetic decisions (absolute/relative tolerance {TOLERANCE:g})")


if __name__ == "__main__":
    main()
