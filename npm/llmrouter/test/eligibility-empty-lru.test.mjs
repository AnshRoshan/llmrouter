/** Same valid empty-grant LRU/restore fixture as Python; no dispatch. */
import test from "node:test";
import assert from "node:assert/strict";
import {mkdtempSync,readFileSync,rmSync,writeFileSync} from "node:fs";
import {join} from "node:path";
import {tmpdir} from "node:os";
import {BackendRegistry,BackendSpec,CacheSemantics,PriceCard,PriceRegistry,
  PolicyEngine,RoutingRequest,identityConfig,WorkloadResolver,loadCases,evaluateCases} from "../dist/index.js";

const f=JSON.parse(readFileSync(new URL("../../../llmrouter/tests/fixtures/eligibility-empty-lru-v1.json",import.meta.url),"utf8"));
const M=f.model_id,B=f.backends,steps=f.steps,empty=steps[2];
const ids=[identityConfig("legacy-v1"),identityConfig("canonical-v2","quota-host-lru")];
function engine(identity){
  const e=new PolicyEngine(new PriceRegistry(new Map([[M,new PriceCard(M,1,1,new CacheSemantics(),200000,true,true,undefined,100,{chat:.8})]])),
    new BackendRegistry([new BackendSpec(B.A,{models:[M],costFactor:.1}),new BackendSpec(B.B,{models:[M],costFactor:1})]),
    new WorkloadResolver(),undefined,null,null,identity);
  e.sessions.maxSessions=f.max_sessions;return e;
}
function payload(step){return {messages:[{role:"system",content:"s".repeat(f.prefix_chars)},{role:"user",content:"synthetic eligibility"}],
  workload:"chat",session_id:step.session_id,constraints:{allowed_pairs:step.allowed.map(k=>({model_id:M,backend_id:B[k]}))}};}
function request(e,step){return RoutingRequest.fromPayload(payload(step),e.identity);}
function checkDecision(d,step){assert.deepEqual([d.modelId,d.backendId],[M,B[step.expected]]);
  assert.deepEqual(d.candidates.map(c=>c.modelId+"@"+c.backendId).sort(),step.allowed.map(k=>M+"@"+B[k]).sort());}
for(const id of ids) for(const denied of [false,true])test(`${id.scheme}: ${denied?"explicit denial":"omit denial"} preserves capacity eviction and restored route`,()=>{
  const e=engine(id), first=request(e,steps[0]).stickyKey(),second=request(e,steps[1]).stickyKey(),third=request(e,steps[3]).stickyKey();
  for(const step of steps){const req=request(e,step);
    if(step===empty){const old=e.sessions.peek(first),before=JSON.stringify(old);
      if(denied){const count=e.decisionCount;assert.throws(()=>e.decide(req,step.now),/allowed_pairs explicitly empty; no eligible routes/);
        assert.equal(e.sessions.peek(first),old);assert.equal(JSON.stringify(old),before);assert.equal(e.decisionCount,count);}
      assert.equal(old.lastSeen,steps[0].now);continue;}
    if(step===steps.at(-1)){assert.equal(e.sessions.peek(first),null);assert(e.sessions.peek(second));assert(e.sessions.peek(third));
      const d=e.decide(req,step.now);checkDecision(d,step);assert(!d.reusedSession&&!d.switched);continue;}
    const d=e.decide(req,step.now);checkDecision(d,step);e.recordDecision(req,d,null,step.now);
  }
});
for(const id of ids)test(`${id.scheme}: empty first and expired grants do not lookup`,()=>{
  const e=engine(id),first=request(e,steps[0]),denied=request(e,empty),key=first.stickyKey();
  const touch=e.sessions.touch; e.sessions.touch=()=>{throw new Error("denied lookup");};
  assert.throws(()=>e.decide(denied,100),/explicitly empty/);assert.equal(e.sessions.peek(key),null);assert.equal(e.decisionCount,0);
  e.sessions.touch=touch;
  e.recordDecision(first,e.decide(first,100),null,100);
  const old=e.sessions.peek(key),before=JSON.stringify(old),count=e.decisionCount;
  for(const tick of [old.expiresAt,old.expiresAt+1]){
    e.sessions.touch=()=>{throw new Error("denied lookup");};
    assert.throws(()=>e.decide(denied,tick),/explicitly empty/);
    assert.equal(e.sessions.peek(key),old);assert.equal(JSON.stringify(old),before);assert.equal(e.decisionCount,count);
  }
  e.sessions.touch=touch;
  const d=e.decide(request(e,steps.at(-1)),old.expiresAt+2);checkDecision(d,steps.at(-1));assert(!d.reusedSession);assert.equal(e.sessions.peek(key),null);
  const other=id.scheme==="legacy-v1"?ids[1]:ids[0];
  assert.throws(()=>e.decide(RoutingRequest.fromPayload(payload(empty),other),4000),/identity/);
  assert.throws(()=>e.decide(denied,4000,null,false),/explicitly empty/);
});
test("actual evaluator counts denied row and checks restoration",t=>{
  const dir=mkdtempSync(join(tmpdir(),"llmrouter-eligibility-empty-"));t.after(()=>rmSync(dir,{recursive:true,force:true}));
  const rows=steps.map(step=>{const row=payload(step);row.expected_candidate_pairs=row.constraints.allowed_pairs;
    if(step.expected!==null)Object.assign(row,{expected_model:M,expected_backend:B[step.expected]});return row;});
  const path=join(dir,"eligibility.jsonl");writeFileSync(path,rows.map(row=>JSON.stringify(row)).join("\n")+"\n");
  const report=evaluateCases(engine(ids[0]),loadCases(path),"auto",false);
  assert.deepEqual([report.cases,report.routed,report.unroutable],[5,4,[3]]);
  assert.deepEqual(report.misroutes,[]);assert.deepEqual(report.pair_violations,[]);
});
