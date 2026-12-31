"""Fixed-clock actual Python/Node detached SDK latency-snapshot parity."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
NODE = ROOT / "npm" / "llmrouter"
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))
from llmrouter import (BackendRegistry, BackendSpec, Constraints, Message, PriceCard,
                       PriceRegistry, Router, RoutingRequest, WorkloadClass)
from llmrouter.canonical_identity import IdentityConfig

FIXTURE = ROOT / "llmrouter" / "tests" / "fixtures" / "pair-latency-v1.json"
SOURCE = "latency_source=trusted_attempt_p50"
NODE_PROBE = """
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { BackendRegistry, BackendSpec, PriceCard, PriceRegistry, CacheSemantics, PolicyEngine,
  WorkloadResolver, DEFAULT_CONFIG, RoutingRequest, identityConfig } from './dist/index.js';
const fixture=JSON.parse(readFileSync(0,'utf8'));
const identity=identityConfig('canonical-v2','fixture-latency');
const models=['a-model','b-model','c-model'];
const cards=new Map(models.map((m,i)=>[m,new PriceCard(m,1,1,new CacheSemantics(),
  200000,true,false,undefined,new Set(),{chat:.8},[100,800,10][i])]));
const e=new PolicyEngine(new PriceRegistry(cards),
  new BackendRegistry([new BackendSpec('shared',{models})]),new WorkloadResolver(),DEFAULT_CONFIG,null,null,identity);
const req=RoutingRequest.fromPayload({messages:[{role:'user',content:'xxxx'}],workload:'chat',
  session_id:'aff2:'+'d'.repeat(64),expected_turns:5,expected_gap_s:30,
  constraints:{allowed_pairs:models.slice(0,2).map(model_id=>({model_id,backend_id:'shared'}))}},identity);
const before={...e.backends.peekHealth("shared")};
const results=fixture.cases.map(c=>{
  try {
    const d=e.decideDetachedWithLatency(req,null,fixture.context,
      c.absent?null:{...fixture.signals,...(c.patch??{})},c.now);
    if (!c.applied) assert.deepEqual(d.toPayload(),e.decideDetached(req,null,c.now).toPayload());
    return {id:c.id,decision:d.toPayload()};
  } catch (err) {
    if (!String(err).includes('invalid trusted latency')) throw err;
    return {id:c.id,rejected:true};
  }
});
assert.deepEqual({...e.backends.peekHealth("shared")},before);
assert.equal(e.decisionCount,0);assert.equal(e.sessions.size,0);
console.log(JSON.stringify(results));
"""


def require(condition, field):
    if not condition:
        raise RuntimeError(f"pair latency parity mismatch: {field}")


def python_rows(fixture):
    models = ("a-model", "b-model", "c-model")
    identity = IdentityConfig("canonical-v2", "fixture-latency")
    cards = {m: PriceCard(m, 1, 1, quality_prior={"chat": .8}, p50_latency_ms=p)
             for m, p in zip(models, (100,800,10))}
    r = Router(PriceRegistry(cards), BackendRegistry([BackendSpec("shared",models=models)]),
               identity=identity)
    req = RoutingRequest((Message("user","xxxx"),), workload=WorkloadClass.CHAT,
                         session_id="aff2:"+"d"*64, identity=identity, expected_turns=5, expected_gap_s=30,
                         constraints=Constraints(allowed_pairs=frozenset((m,"shared") for m in models[:2])))
    before = replace(r.backends.peek_health("shared"))
    for c in fixture["cases"]:
        signals = None if c.get("absent") else {**fixture["signals"], **c.get("patch",{})}
        try:
            d = r.engine.decide_detached_with_latency(req,None,fixture["context"],signals,now=c["now"])
        except ValueError as exc:
            if "invalid trusted latency" not in str(exc):
                raise
            yield {"id":c["id"],"rejected":True}
        else:
            if not c["applied"]:
                require(d.to_payload() == r.engine.decide_detached(req,None,now=c["now"]).to_payload(), c["id"] + " exact baseline")
            yield {"id":c["id"],"decision":d.to_payload()}
    require(r.backends.peek_health("shared") == before, "unchanged health")
    require(r.stats()["decisions"] == 0 and len(r.sessions) == 0 and r.last_decision is None, "unchanged router state")



def append_reducer_cases(fixture):
    """Feed actual offline CLI output into both SDKs, not a hand-built snapshot."""
    expected = FIXTURE.with_name("attempt-latency-expected.synthetic.json")
    timing = FIXTURE.with_name("attempt-latency-timings.synthetic.json")
    expected_sha = "edead054f177306d47f541e8d5baaf3b01ee92ef9d0a0ca2d257937d3f547009"
    timing_sha = "2c911a526657dc397f9f64c0f5d0f2ae47a640d8c8f52d6fb98608946cd6669c"

    def invoke(path, digest, now_ms, exit_code):
        result = subprocess.run([sys.executable, str(ROOT / "llmrouter/scripts/reduce_attempt_latency.py"),
                                 "--expected", str(expected), "--expected-sha256", expected_sha,
                                 "--timings", str(path), "--timings-sha256", digest,
                                 "--now-ms", str(now_ms)], capture_output=True, text=True, timeout=15)
        require(result.returncode == exit_code, "offline reducer exit")
        return json.loads(result.stdout)

    fresh = invoke(timing, timing_sha, 100000, 0)
    require(fresh["snapshot"]["rows"] == [
        {"model_id":"a-model", "backend_id":"shared", "sample_count":4, "p50_ms":1500},
        {"model_id":"b-model", "backend_id":"shared", "sample_count":4, "p50_ms":100},
    ], "nearest-rank reducer output")
    expired = invoke(timing, timing_sha, 100500, 3)
    with tempfile.TemporaryDirectory() as tmp:
        partial = json.loads(timing.read_bytes())
        partial["attempts"] = [r for r in partial["attempts"] if r["model_id"] == "a-model"]
        raw = json.dumps(partial).encode()
        path = Path(tmp) / "partial.json"
        path.write_bytes(raw)
        incomplete = invoke(path, hashlib.sha256(raw).hexdigest(), 100000, 3)
    require(expired["snapshot"] is None and expired["baseline_reasons"] == ["expired"], "expired reducer")
    require(incomplete["snapshot"] is None and incomplete["baseline_reasons"] == ["insufficient_known_successes"],
            "partial reducer")
    fixture["cases"].extend([
        {"id":"reducer-fresh", "now":100, "applied":True, "selected":"b-model",
         "latency":{"a-model":1500,"b-model":100}, "patch":fresh["snapshot"]},
        {"id":"reducer-snapshot-aged-in-sdk", "now":100.5, "applied":False,
         "selected":"a-model", "latency":{"a-model":100,"b-model":800}, "patch":fresh["snapshot"]},
        {"id":"reducer-expired", "now":100.5, "applied":False, "selected":"a-model",
         "latency":{"a-model":100,"b-model":800}, "absent":expired["snapshot"] is None},
        {"id":"reducer-partial", "now":100, "applied":False, "selected":"a-model",
         "latency":{"a-model":100,"b-model":800}, "absent":incomplete["snapshot"] is None},
    ])

def main():
    if not (NODE / "dist" / "index.js").is_file():
        raise SystemExit("Build the checkout's Node SDK first: cd npm/llmrouter && npm run build")
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    append_reducer_cases(fixture)
    node = subprocess.run(["node","--input-type=module","-e",NODE_PROBE],cwd=NODE,
                          input=json.dumps(fixture),encoding="utf-8",capture_output=True,
                          check=True,timeout=60)
    py, js = list(python_rows(fixture)), json.loads(node.stdout)
    require(len(py) == len(js) == len(fixture["cases"]), "cohort")
    for case, a, b in zip(fixture["cases"],py,js):
        name = case["id"]
        require(a["id"] == b["id"] == name, "request ID")
        require(a.get("rejected",False) == b.get("rejected",False) == case.get("reject",False), name)
        if case.get("reject"):
            continue
        left,right=a["decision"],b["decision"]
        require(left["model_id"] == right["model_id"] == case["selected"], f"{name} selected model")
        for key in ("model_id","backend_id","reused_session","switched","stranded","ttl_by_segment"):
            require(left[key] == right[key], f"{name} {key}")
        require(len(left["candidates"]) == len(right["candidates"]), f"{name} count")
        for x,y in zip(left["candidates"],right["candidates"]):
            for k in ("model_id","backend_id","latency_ms"):
                require(x[k] == y[k], f"{name} {k}")
            require(x["latency_ms"] == case["latency"][x["model_id"]], f"{name} numeric latency anchor")
            for k in ("score","cost_usd","quality","affinity","switch_cost_usd"):
                require(math.isclose(x[k],y[k],rel_tol=1e-12,abs_tol=1e-12), f"{name} {k}")
            require((SOURCE in x["reasons"]) == (SOURCE in y["reasons"]) == case["applied"], f"{name} marker")
    print(f"pair latency parity: {len(py)} matched accepted/rejected synthetic detached SDK cases")


if __name__ == "__main__":
    main()
