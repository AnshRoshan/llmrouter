"""Fixed-clock actual Python/Node detached SDK latency-snapshot parity."""
from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
NODE = ROOT / "npm" / "llmrouter"
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))
from llmrouter import (BackendRegistry, BackendSpec, Constraints, Message, PriceCard,
                       PriceRegistry, Router, RoutingRequest, WorkloadClass)
from llmrouter.canonical_identity import IdentityConfig

FIXTURE = ROOT / "llmrouter" / "tests" / "fixtures" / "pair-latency-v1.json"
SOURCE = "latency_source=trusted_attempt_p50"
NODE_PROBE = """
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
console.log(JSON.stringify(fixture.cases.map(c=>{
  try {
    const d=e.decideDetachedWithLatency(req,null,fixture.context,
      c.absent?null:{...fixture.signals,...(c.patch??{})},c.now);
    return {id:c.id,decision:d.toPayload()};
  } catch (err) {
    if (!String(err).includes('invalid trusted latency')) throw err;
    return {id:c.id,rejected:true};
  }
})));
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
    for c in fixture["cases"]:
        signals = None if c.get("absent") else {**fixture["signals"], **c.get("patch",{})}
        try:
            d = r.engine.decide_detached_with_latency(req,None,fixture["context"],signals,now=c["now"])
        except ValueError as exc:
            if "invalid trusted latency" not in str(exc):
                raise
            yield {"id":c["id"],"rejected":True}
        else:
            yield {"id":c["id"],"decision":d.to_payload()}


def main():
    if not (NODE / "dist" / "index.js").is_file():
        raise SystemExit("Build the checkout's Node SDK first: cd npm/llmrouter && npm run build")
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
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
        for key in ("model_id","backend_id","reused_session","switched","stranded","ttl_by_segment"):
            require(left[key] == right[key], f"{name} {key}")
        require(len(left["candidates"]) == len(right["candidates"]), f"{name} count")
        for x,y in zip(left["candidates"],right["candidates"]):
            for k in ("model_id","backend_id","latency_ms"):
                require(x[k] == y[k], f"{name} {k}")
            for k in ("score","cost_usd","quality","affinity","switch_cost_usd"):
                require(math.isclose(x[k],y[k],rel_tol=1e-12,abs_tol=1e-12), f"{name} {k}")
            require((SOURCE in x["reasons"]) == (SOURCE in y["reasons"]) == case["applied"], f"{name} marker")
    print(f"pair latency parity: {len(py)} matched accepted/rejected synthetic detached SDK cases")


if __name__ == "__main__":
    main()
