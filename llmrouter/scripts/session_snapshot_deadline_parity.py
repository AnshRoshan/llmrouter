"""Actual legacy session deadline snapshot exchange, not full state portability."""
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))
from llmrouter import Router, RoutingRequest, Usage, restore_snapshot, take_snapshot  # noqa: E402

FIXTURE = json.loads((ROOT / "llmrouter/tests/fixtures/session-snapshot-deadlines.json").read_text())
FIRST = FIXTURE["request"]["messages"][0]
PAYLOAD = {**FIXTURE["request"], "messages": [
    {"role": FIRST["role"], "content": FIRST["content"] * FIRST["repeat"]},
    *FIXTURE["request"]["messages"][1:],
]}
CASES = FIXTURE["cases"] + FIXTURE["refused"]

NODE = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {buildEngine, RoutingRequest, restoreSnapshot, takeSnapshot} from './dist/index.js';
const {cases, payload, python} = JSON.parse(readFileSync(0,'utf8'));
const req=RoutingRequest.fromPayload(payload),key=req.stickyKey();
const clock=(mono,wall)=>{
  Object.defineProperty(globalThis,'performance',{value:{now:()=>mono*1000},configurable:true});
  Date.now=()=>wall*1000;
};
const out=cases.map((c,i)=>{
  clock(c.restored,1007200);
  const target=buildEngine();
  if(c.deadline===undefined){
    assert.throws(()=>restoreSnapshot(target,python[i]),/session deadline|due session/);
    assert.equal(target.sessions.size,0);
  }else{
    restoreSnapshot(target,python[i]);
    assert.equal(target.sessions.peek(key).expiresAt,c.deadline);
    assert.equal(Boolean(target.sessions.touch(key,c.feedback)),c.live);
  }
  // An explicit legacy ID permits inspecting the shared expiry fields.
  // Legacy fingerprints are intentionally different: don't claim cross-
  // runtime warm routing, feedback attribution, or learning transfer.
  clock(1000,1000000);
  const source=buildEngine();
  for(let n=0;n<2;n++)source.recordDecision(req,source.decide(req,1000),{cacheReadTokens:20,cacheWriteTokens:80},1000);
  if(c.unset)source.sessions.peek(key).expiresAt=0;
  clock(c.saved,1000000);
  const snapshot=takeSnapshot(source);
  const row=snapshot.sessions[key],other=python[i].sessions[key];
  assert.equal(row.expires_in,other.expires_in);
  assert.equal(row.expires_at_set,other.expires_at_set);
  return snapshot;
});
console.log(JSON.stringify(out));
"""


def main():
    req = RoutingRequest.from_payload(PAYLOAD)
    snapshots = []
    for c in CASES:
        source = Router.pure()
        with patch("time.monotonic", return_value=1000), patch("time.time", return_value=1_000_000):
            for _ in range(2):
                source.note_decision(req, source.decide(req))
                source.note_usage(req, Usage(cache_read_tokens=20, cache_write_tokens=80))
        if c.get("unset"):
            source.sessions.peek(req.sticky_key()).expires_at = 0
        with patch("time.monotonic", return_value=c["saved"]), patch("time.time", return_value=1_000_000):
            snapshots.append(take_snapshot(source))
    proc = subprocess.run(["node", "--input-type=module", "-e", NODE],
                          cwd=ROOT / "npm/llmrouter",
                          input=json.dumps({"cases": CASES, "payload": PAYLOAD, "python": snapshots}),
                          text=True, check=True, capture_output=True, timeout=25)
    js = json.loads(proc.stdout)
    if len(js) != len(CASES):
        raise RuntimeError("missing session deadline parity rows")
    for c, snap in zip(CASES, js):
        target = Router.pure()
        with patch("time.monotonic", return_value=c["restored"]), patch("time.time", return_value=1_007_200):
            if "deadline" not in c:
                try:
                    restore_snapshot(target, snap)
                except ValueError:
                    if target.sessions.peek(req.sticky_key()) is not None:
                        raise RuntimeError("rejected session snapshot mutated state")
                else:
                    raise RuntimeError(f"unrepresentable deadline accepted: {c['id']}")
                continue
            restore_snapshot(target, snap)
            restored = target.sessions.peek(req.sticky_key())
            if restored.expires_at != c["deadline"] or bool(
                    target.sessions.touch(req.sticky_key(), c["feedback"])) is not c["live"]:
                raise RuntimeError(f"session snapshot parity mismatch: {c['id']}")
    print(f"Session deadline snapshot parity: {2 * len(CASES)} legacy cross-runtime expiry cases matched")


if __name__ == "__main__":
    main()
