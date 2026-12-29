import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  BackendRegistry, BackendSpec, PriceCard, PriceRegistry, PolicyEngine, CacheSemantics,
  RoutingRequest, WorkloadClass, WorkloadSource, SessionPolicy, identityConfig,
  WorkloadResolver, DEFAULT_CONFIG,
} from "../dist/index.js";
import { resolvePairLatencies } from "../dist/latency_snapshot.js";

const fixture=JSON.parse(readFileSync(new URL("../../../llmrouter/tests/fixtures/pair-latency-v1.json",import.meta.url),"utf8"));
const identity=identityConfig("canonical-v2","fixture-latency");
const models=["a-model","b-model","c-model"], pairs=models.slice(0,2).map(model_id=>({model_id,backend_id:"shared"}));
const SOURCE="latency_source=trusted_attempt_p50";
const card=(m,latency=800)=>new PriceCard(m,1,1,new CacheSemantics(),200000,true,false,undefined,new Set(),{chat:.8},latency);
const engine=(cards,backends)=>new PolicyEngine(new PriceRegistry(new Map(cards.map(c=>[c.modelId,c]))),
  new BackendRegistry(backends),new WorkloadResolver(),DEFAULT_CONFIG,null,null,identity);
const shared=()=>engine(models.map((m,i)=>card(m,[100,800,10][i])),[new BackendSpec("shared",{models})]);
const request=(allowed=pairs,{cap=null,long=false}={})=>RoutingRequest.fromPayload({
  messages:[...(long?[{role:"system",content:"x".repeat(8000)}]:[]),{role:"user",content:"xxxx"}],
  workload:"chat",session_id:"aff2:"+"d".repeat(64),expected_turns:5,expected_gap_s:30,
  constraints:{...(allowed===null?{}:{allowed_pairs:allowed}),max_cost_usd:cap}
},identity);
const decide=(e,r,signals,now=100,s=null,context=fixture.context)=>e.decideDetachedWithLatency(r,s,context,signals,now);
const rows=(...entries)=>({...structuredClone(fixture.signals),rows:entries.map(([model_id,backend_id,p50_ms])=>({model_id,backend_id,sample_count:10,p50_ms}))});
const near=(a,b)=>assert.ok(Math.abs(a-b)<1e-12,`${a} != ${b}`);
const snapshotHealth=(e,b)=>({...e.backends.peekHealth(b)});

test("shared independent fixture through actual SDK: score, selected pair and exact baseline fallback",()=>{
  const e=shared(),req=request(),before=snapshotHealth(e,"shared");
  assert.deepEqual(decide(e,req,undefined).toPayload(),e.decideDetached(req,null,100).toPayload());
  assert.deepEqual(decide(e,req,{...fixture.signals,rows:[...fixture.signals.rows].reverse()}).toPayload(),decide(e,req,fixture.signals).toPayload());
  for(const c of fixture.cases){
    const signal=c.absent?null:{...structuredClone(fixture.signals),...structuredClone(c.patch??{})};
    const copy=structuredClone(signal);
    if(c.reject){assert.throws(()=>decide(e,req,signal,c.now),/invalid trusted latency/,c.id);continue;}
    const old=e.decideDetached(req,null,c.now),d=decide(e,req,signal,c.now);
    assert.equal(d.modelId,c.selected,c.id);assert.equal(d.backendId,"shared",c.id);
    for(const candidate of d.candidates){
      const m=candidate.modelId,base=old.candidates.find(x=>x.modelId===m);
      assert.equal(candidate.latencyMs,c.latency[m],c.id);near(candidate.score,c.score[m]);
      assert.equal(candidate.reasons.includes(SOURCE),c.applied,c.id);
      assert.deepEqual([candidate.quality,candidate.costUsd,candidate.affinity,candidate.switchCostUsd],
        [base.quality,base.costUsd,base.affinity,base.switchCostUsd],c.id);
    }
    if(!c.applied) assert.deepEqual(d.toPayload(),old.toPayload(),c.id);
    assert.deepEqual(signal,copy,c.id);
  }
  assert.deepEqual(snapshotHealth(e,"shared"),before);
  assert.equal(e.decisionCount,0);assert.equal(e.sessions.size,0);
});

test("whole end-to-end p50 replaces backend-wide latency, not an additive queue/cold term",()=>{
  const e=shared(),req=request(),h=e.backends.health("shared");
  h.ewmaLatencyMs=1000;h.inFlight=25;const before={...h};
  assert.deepEqual(e.decideDetached(req,null,100).candidates.map(x=>x.latencyMs),[1125,1125]);
  const d=decide(e,req,fixture.signals);
  assert.equal(d.modelId,"b-model");assert.equal(d.candidates.find(c=>c.modelId==="a-model").latencyMs,1500);
  assert.equal(d.candidates.find(c=>c.modelId==="b-model").latencyMs,100);assert.deepEqual({...h},before);
  const data=JSON.stringify(d.toPayload());
  for(const k of ["scope_ref","frame_ref","source_ref","source_epoch","cohort_ref"]) assert.ok(!data.includes(fixture.context[k]));
});

test("invalid context or metadata rejected before scoring; no arbitrary accessor invoked",()=>{
  const e=shared(),req=request();
  e.decideInternal=()=>{throw new Error("unexpected scoring");};
  for(const c of [{...fixture.context,session_key:"sid:aff2:"+"f".repeat(64)},{...fixture.context,max_age_ms:false},{...fixture.context,min_samples:0},
    {...fixture.context,max_window_ms:60001},{...fixture.context,scope_ref:"raw-tenant"},
    {...fixture.context,extra:"fixture"},[]]){
    assert.throws(()=>decide(e,req,fixture.signals,100,null,c),/invalid trusted latency/);
  }
  for(const now of [-1,NaN,Infinity,2**53]) assert.throws(()=>decide(e,req,fixture.signals,now),/invalid/);
  const getter={...fixture.signals};Object.defineProperty(getter,"rows",{get(){throw new Error("accessor invoked");}});
  for(const invalid of [{...fixture.signals,rows:Array(18).fill(fixture.signals.rows[0])},
    {...fixture.signals,rows:[{...fixture.signals.rows[0],p50_ms:NaN}]},
    {...fixture.signals,rows:[{...fixture.signals.rows[0],p50_ms:3600001}]},getter]){
    assert.throws(()=>decide(e,req,invalid),/invalid trusted latency/);
  }
});

test("signals do not authorize any additional exact pairs, missing health remains missing",()=>{
  const e=shared(),req=request([pairs[1]]);
  assert.throws(()=>decide(e,req,fixture.signals),/invalid trusted latency/);
  const valid=rows(["b-model","shared",0]);
  assert.equal(decide(e,req,valid).modelId,"b-model");
  for(const p of [null,[],[{model_id:"not-configured",backend_id:"shared"}]]){
    assert.throws(()=>decide(e,request(p),null),/detached|unknown/);
  }
  e.backends.healthMap.delete("shared");
  assert.throws(()=>decide(e,req,valid),/every candidate/);
  assert.equal(e.backends.peekHealth("shared"),undefined);
});

test("over-cap authorized cohort is not truncated or partly enriched",()=>{
  const ps=Array.from({length:17},(_,i)=>({model_id:"model",backend_id:`b${i}`}));
  const e=engine([card("model")],ps.map(p=>new BackendSpec(p.backend_id,{models:["model"]})));
  const req=request(ps),old=e.decideDetached(req,null,100);
  const partial=rows(...ps.slice(1).map(p=>[p.model_id,p.backend_id,1]));
  assert.deepEqual(decide(e,req,partial).toPayload(),old.toPayload());
  assert.equal(old.candidates.length,17);
  assert.throws(()=>decide(e,req,rows(...ps.map(p=>[p.model_id,p.backend_id,1]))),/invalid trusted latency/);
});

test("local health gates and exact measured zero/fresh velocity preserve capacity",()=>{
  const e=engine([card("model")],[new BackendSpec("a",{models:["model"],maxConcurrency:2,coldStartRisk:.5}),
    new BackendSpec("b",{models:["model"]})]);
  const ps=["a","b"].map(backend_id=>({model_id:"model",backend_id})),req=request(ps);
  const s=rows(["model","a",250],["model","b",500]),h=e.backends.health("a");
  h.inFlight=1;h.ewmaLatencyMs=1000;
  assert.equal(decide(e,req,s).backendId,"a");
  assert.equal(decide(e,req,s).candidates[0].latencyMs,250);
  for(const [inFlight,openUntil,halfOpenProbes,rateLimitedUntil] of [[2,0,0,0],[0,101,0,0],[0,100,1,0],[0,0,0,101]]){
    Object.assign(h,{inFlight,openUntil,halfOpenProbes,rateLimitedUntil});const before={...h};
    const d=decide(e,req,s);
    assert.equal(d.backendId,"b");assert.deepEqual(d.candidates.map(c=>c.backendId),["b"]);assert.deepEqual({...h},before);
  }
  Object.assign(h,{inFlight:0,openUntil:100,halfOpenProbes:0,rateLimitedUntil:0});
  const before={...h};assert.equal(decide(e,req,s).backendId,"a");assert.deepEqual({...h},before);
  e.backends.healthMap.delete("a");assert.equal(decide(e,req,s).backendId,"b");assert.equal(e.backends.peekHealth("a"),undefined);
});

test("same-model sticky actual choice and budget fallback unchanged when measured candidate ranks first",()=>{
  const e=engine([card("model")],[new BackendSpec("a",{models:["model"],costFactor:1}),
    new BackendSpec("b",{models:["model"],costFactor:2})]);
  const ps=["a","b"].map(backend_id=>({model_id:"model",backend_id})),req=request(ps,{long:true});
  const s=rows(["model","a",1500],["model","b",100]);
  const session=new SessionPolicy(req.stickyKey(),WorkloadClass.Chat,WorkloadSource.ExplicitTag,.9,"model","a",90,99);
  Object.assign(session,{expiresAt:120,turnsSeen:1,prefixTokens:2000,invalidatorsHash:req.invalidatorsFingerprint()});
  const before={...session};
  const old=e.decideDetached(req,session,100),d=decide(e,req,s,100,session);
  assert.equal(d.candidates[0].backendId,"b");assert.equal(d.backendId,"a");assert.equal(old.backendId,"a");
  assert.deepEqual({...session},before);
  assert.equal(decide(e,request(ps,{cap:0}),s).backendId,"a");
  assert.deepEqual(decide(e,request(ps,{cap:.0006}),s).candidates.map(c=>c.backendId),["a"]);
  assert.equal(e.decisionCount,0);assert.equal(e.sessions.size,0);
});

test("measured preview stays read-only and cross-model migration lock still applies",()=>{
  const e=shared(),req=request(pairs,{long:true});
  const session=new SessionPolicy(req.stickyKey(),WorkloadClass.Chat,WorkloadSource.ExplicitTag,.9,
    "a-model","shared",90,99);
  Object.assign(session,{expiresAt:120,turnsSeen:1,switchedAt:95,prefixTokens:2000,invalidatorsHash:req.invalidatorsFingerprint()});
  const before={...session},health=snapshotHealth(e,"shared");
  const forbidden=()=>{throw new Error("unexpected mutable/classifier path");};
  e.resolver.resolve=forbidden;e.backends.health=forbidden;
  for(const n of ["get","put","observe"]) e.resolver.fingerprints[n]=forbidden;
  for(const n of ["get","touch","put","peek"]) e.sessions[n]=forbidden;
  const d=decide(e,req,fixture.signals,100,session);
  assert.equal(d.candidates[0].modelId,"b-model");assert.equal(d.modelId,"a-model");
  assert.deepEqual({...session},before);assert.deepEqual(snapshotHealth(e,"shared"),health);
  assert.equal(e.sessions.size,0);assert.equal(e.resolver.fingerprints.size,0);assert.equal(e.decisionCount,0);
});

test("exact model/backend tuple keys cannot collide on delimiter-like IDs",()=>{
  const ps=[{model_id:"m@x",backend_id:"b"},{model_id:"m",backend_id:"x@b"}];
  const e=engine(ps.map(p=>card(p.model_id)),ps.map(p=>new BackendSpec(p.backend_id,{models:[p.model_id]})));
  const d=decide(e,request(ps),rows(["m@x","b",1500],["m","x@b",100]));
  assert.equal(d.modelId,"m");assert.equal(d.backendId,"x@b");
  assert.deepEqual(d.candidates.map(c=>[c.modelId,c.backendId,c.latencyMs]),[["m","x@b",100],["m@x","b",1500]]);
});

test("Unicode scalar pair ID bound matches shared fixture including astral and lone surrogate",()=>{
  for(const c of fixture.pair_id_bounds){
    const id=c.character.repeat(c.count);
    const e=engine([card(id)],[new BackendSpec(id,{models:[id]})]);
    const ps=[{model_id:id,backend_id:id}],signal=rows([id,id,123]);
    if(c.accepted){
      const d=decide(e,request(ps),signal);
      assert.deepEqual([d.modelId,d.backendId,d.candidates[0].latencyMs],[id,id,123],c.id);
    }else{
      assert.throws(()=>request(ps),/allowed_pairs/,c.id);
      // Standalone snapshot shape rejects the row even with a pretend invalid
      // eligible pair; actual request/fleet validation rejects it first.
      assert.throws(()=>resolvePairLatencies(fixture.context,signal,[{modelId:id,backendId:id}],
        fixture.context.session_key,100),/invalid trusted latency/,c.id);
    }
  }
});
