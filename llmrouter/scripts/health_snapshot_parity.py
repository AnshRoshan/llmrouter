"""Actual Python/Node legacy snapshot exchange of health deadlines, no provider.

This validates only shared health fields and their effect on decisions. It does
not claim full legacy-state transfer or bypass the canonical runtime boundary.
"""
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))

from llmrouter import Router, RoutingRequest, restore_snapshot, take_snapshot  # noqa: E402
from llmrouter.fleet_config import parse_fleet  # noqa: E402

FIXTURE = json.loads((ROOT / "llmrouter/tests/fixtures/health-snapshot-deadlines.json").read_text())
REQUEST = {"messages": [{"role": "user", "content": "synthetic"}], "workload": "chat",
           "constraints": {"allowed_pairs": [
               {"model_id": "synthetic-model", "backend_id": backend} for backend in ("a", "b")]}}


NODE = r"""
import {readFileSync} from 'node:fs';
import assert from 'node:assert/strict';
import {parseFleet, PolicyEngine, WorkloadResolver, RoutingRequest,
        takeSnapshot, restoreSnapshot} from './dist/index.js';
const {fixture, request, python} = JSON.parse(readFileSync(0, 'utf8'));
const req = RoutingRequest.fromPayload(request);
const clock = (mono, wall) => {
  Object.defineProperty(globalThis, 'performance', {value: {now: () => mono * 1000}, configurable: true});
  Date.now = () => wall * 1000;
};
function engine() {
  const {prices, backends} = parseFleet(fixture.fleet);
  return new PolicyEngine(prices, backends, new WorkloadResolver());
}
const rows = fixture.cases.map((c,i) => {
  clock(c.restored, 1007200);
  const target = engine();
  restoreSnapshot(target, python[i]);
  const restored = target.backends.health('a');
  assert.equal(restored.openUntil, c.open);
  assert.equal(restored.rateLimitedUntil, c.rate);
  assert.equal(restored.isHalfOpen(c.restored), c.half_open);
  assert.equal(target.decide(req,c.restored,null,false).backendId,c.route);
  clock(c.saved, 1000000);
  const source = engine(), h = source.backends.health('a');
  for (let j=0; j<c.failures; j++) h.recordFailure('synthetic',c.retry,1000);
  const snap = takeSnapshot(source);
  assert.deepEqual(snap.backend_health,python[i].backend_health);
  return snap;
});
console.log(JSON.stringify(rows));
"""


def engine():
    return Router(*parse_fleet(FIXTURE["fleet"]))


def main():
    snapshots = []
    for c in FIXTURE["cases"]:
        source = engine()
        h = source.backends.health("a")
        for _ in range(c["failures"]):
            h.record_failure("synthetic", retry_after_s=c["retry"], now=1000)
        with patch("time.monotonic", return_value=c["saved"]), patch("time.time", return_value=1_000_000):
            snapshots.append(take_snapshot(source))
    payload = json.dumps({"fixture": FIXTURE, "request": REQUEST, "python": snapshots})
    proc = subprocess.run(["node", "--input-type=module", "-e", NODE],
                          cwd=ROOT / "npm/llmrouter", input=payload,
                          text=True, check=True, capture_output=True, timeout=25)
    js = json.loads(proc.stdout)
    if len(js) != len(snapshots):
        raise RuntimeError("missing health parity rows")
    req = RoutingRequest.from_payload(REQUEST)
    for c, snap in zip(FIXTURE["cases"], js):
        target = engine()
        with patch("time.monotonic", return_value=c["restored"]), patch("time.time", return_value=1_007_200):
            restore_snapshot(target, snap)
            restored = target.backends.health("a")
            if (restored.open_until != c["open"] or restored.rate_limited_until != c["rate"]
                    or restored.is_half_open(c["restored"]) != c["half_open"]
                    or target.engine.decide(req, now=c["restored"], stateless=True).backend_id != c["route"]):
                raise RuntimeError(f"health parity mismatch: {c['id']}")
    print(f"Health snapshot parity: {2 * len(js)} legacy cross-runtime health gate/decision cases matched")


if __name__ == "__main__":
    main()
