import test from "node:test";
import assert from "node:assert/strict";
import {
  AffinityOutcomeCoordinator, buildEngine, identityConfig, RoutingRequest,
  WorkloadClass, WorkloadSource, SessionPolicy, takeSnapshot,
} from "../dist/index.js";

const IDENTITY=identityConfig("canonical-v2","trusted-fixture");
const SCOPE="trusted-scope",REF="a".repeat(64),SID="aff2:"+"b".repeat(64);
const PAIR={model_id:"gpt-mini-class",backend_id:"openai"};
function req(sessionId=SID,{workload="chat",role="system",content="s".repeat(8000),
                           pairs=[PAIR],identity=IDENTITY}={}) {
  return RoutingRequest.fromPayload({
    messages:[{role,content},{role:"user",content:"hello fixture"}],
    workload,session_id:sessionId,expected_gap_s:5,expected_turns:10,
    constraints:pairs===null?{}:{allowed_pairs:pairs},
  },identity);
}
function actualFlow(e,c,clock) {
  const template=req("stable-reference"),decisions=[];
  const issue=rid=>c.issue(SCOPE,{
    session_ref:REF,request_id:rid,prompt_fingerprint:template.promptFingerprint(),
    invalidators_hash:template.invalidatorsFingerprint(),
    select:ctx=>{
      const r=req(ctx.session_key.slice(4)),d=e.decideDetached(r,ctx.session,clock.now);
      decisions.push([r,d,ctx.session]);
      return {planned:{model_id:d.modelId,backend_id:d.backendId},
        authorized_pairs:d.candidates.map(v=>({model_id:v.modelId,backend_id:v.backendId})),
        workload:d.workload,source:d.workloadSource,confidence:d.workloadConfidence,
        prefix_tokens:e.estimatePrefixTokens(r)};
    }
  }).decision;
  const finish=(d,succeed=true)=>{
    const rid=d.request_id;
    c.record(SCOPE,{request_id:rid,decision_id:d.decision_id,event_id:rid+"-event",
      attempt_id:rid+"-attempt",actual:PAIR,outcome:"succeeded",
      usage:{input_tokens:1200,output_tokens:10,cache_read_tokens:800,
        cache_write_tokens:0,cache_miss_tokens:1200}});
    return c.finalize(SCOPE,{request_id:rid,decision_id:d.decision_id,final_event_id:rid+"-final",
      outcome:succeed?"succeeded":"failed",...(succeed?{served_attempt_id:rid+"-attempt"}:{})});
  };
  return {issue,finish,decisions};
}
const close=(a,b)=>assert.ok(Math.abs(a-b)<1e-12, a+" != "+b);
function stripClock(s) { const {saved_wall,...copy}=s; return copy; }
const fields=s=>s===null?null:[s.sessionKey,s.pinnedModel,s.pinnedBackend,s.pinnedAt,
  s.lastSeen,s.expiresAt,s.turnsSeen,s.turnsSeenSemantics,s.invalidatorsHash,s.prefixTokens,
  s.observedCacheHitRate,s.ewma,s.switchedAt,s.strandedCount];

test("authoritative samples change next detached candidate without touching engine",()=>{
  const e=buildEngine(null,undefined,null,IDENTITY),clock={now:100};
  const c=new AffinityOutcomeCoordinator(SCOPE,{clock:()=>clock.now});
  const {issue,finish,decisions}=actualFlow(e,c,clock);
  const before=stripClock(takeSnapshot(e));
  const d1=issue("one"),[,cold,s0]=decisions.at(-1);
  assert.equal(s0,null); assert.equal(cold.reusedSession,false);
  assert.equal(cold.candidates[0].affinity,0); close(cold.candidates[0].costUsd,.001731225);
  assert.equal(c.snapshot(SCOPE,REF),null);
  assert.equal(finish(d1).session_created,true);
  clock.now++;
  const d2=issue("two");
  assert.equal(decisions.at(-1)[1].reusedSession,true);
  assert.equal(finish(d2).learning_applied,true);
  clock.now++;
  const s=c.snapshot(SCOPE,REF),state=fields(s);
  assert.equal(s.turnsSeen,2); close(s.ewma[1],.51); close(s.observedCacheHitRate,.4);
  const d3=issue("three"),[r,warm,snapshot]=decisions.at(-1),candidate=warm.candidates[0];
  assert.equal(warm.reusedSession,true); close(candidate.affinity,.4);
  assert.ok(candidate.costUsd>cold.candidates[0].costUsd); close(candidate.costUsd,.002462925);
  const expected=e.estimateTurnCost(e.prices.require(PAIR.model_id),e.estimatePrefixTokens(r),s.observedCacheHitRate,500,null,e.estimateTotalTokens(r));
  close(candidate.costUsd,expected);
  assert.deepEqual(fields(snapshot),state);
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),state);
  for(let n=0;n<4;n++){
    const repeat=e.decideDetached(r,snapshot,clock.now);
    assert.deepEqual(repeat.candidates,warm.candidates);
    assert.deepEqual(fields(snapshot),state);
  }
  assert.equal(finish(d3,false).turn_recorded,false);
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),state);
  assert.deepEqual(stripClock(takeSnapshot(e)),before);
  assert.equal(e.sessions.size,0); assert.equal(e.decisionCount,0);
});

test("detached skips classifier/fingerprint registry and never allocates health/canary",()=>{
  const e=buildEngine(null,undefined,null,IDENTITY);
  const clf={calls:0,classify(){this.calls++;return {workload:WorkloadClass.Chat,source:WorkloadSource.Classifier,confidence:.8,reason:"fixture"};}};
  e.resolver.classifier=clf;
  const h=e.backends.health("openai");
  h.openUntil=100;
  const before={...h};
  const forbidden=()=>{throw new Error("unexpected live mutation/access");};
  e.resolver.resolve=forbidden; // no arbitrary custom resolver callback
  for(const name of ["get","put","observe"]) e.resolver.fingerprints[name]=forbidden;
  e.backends.health=forbidden;
  for(const name of ["get","touch","put","peek"]) e.sessions[name]=forbidden;
  const r=req(SID,{workload:null,content:"a".repeat(8000)});
  const d=e.decideDetached(r,null,101);
  assert.equal(d.backendId,"openai"); assert.equal(clf.calls,0);
  assert.deepEqual({...h},before); assert.equal(e.resolver.fingerprints.size,0);
  assert.equal(h.halfOpenProbes,0); assert.equal(h.inFlight,0);
  h.halfOpenProbes=1;
  assert.throws(()=>e.decideDetached(r,null,101),/every candidate/);
  assert.equal(h.halfOpenProbes,1);
  // Simulate an inconsistent trusted registry; no lazy health creation.
  e.backends.healthMap.delete("openai");
  assert.throws(()=>e.decideDetached(r,null,101),/every candidate/);
  assert.equal(e.backends.peekHealth("openai"),undefined);
});

function clone(s){
  const copy=new SessionPolicy(s.sessionKey,s.workload,s.source,s.confidence,
    s.pinnedModel,s.pinnedBackend,s.pinnedAt,s.lastSeen);
  copy.switchedAt=s.switchedAt; copy.expiresAt=s.expiresAt; copy.turnsSeen=s.turnsSeen;
  copy.turnsSeenSemantics=s.turnsSeenSemantics; copy.prefixTokens=s.prefixTokens;
  copy.hydrateEwma(...s.ewma,s.observedCacheHitRate); copy.strandedCount=s.strandedCount;
  copy.invalidatorsHash=s.invalidatorsHash;
  return copy;
}
test("detached validates exact internal key, canonical role/digest, identity and snapshot",()=>{
  const e=buildEngine(null,undefined,null,IDENTITY),clock={now:100};
  const c=new AffinityOutcomeCoordinator(SCOPE,{clock:()=>clock.now});
  const {issue,finish,decisions}=actualFlow(e,c,clock);
  finish(issue("one")); const r=decisions.at(-1)[0],s=c.snapshot(SCOPE,REF);
  assert.equal(e.decideDetached(r,s,100).reusedSession,true);
  for(const bad of [
    req("raw-customer-id"),req(SID,{pairs:null}),req(SID,{pairs:[]}),
    req(r.sessionId,{role:"developer"}),req(r.sessionId,{content:"drift"}),
    req(r.sessionId,{identity:identityConfig("canonical-v2","other")}),
  ]) assert.throws(()=>e.decideDetached(bad,s,100),/detached|identity/);
  for(const [field,value] of [
    ["sessionKey","sid:"+SID],["turnsSeenSemantics","legacy_lookup_baseline"],
    ["turnsSeen",0],["expiresAt",100],["lastSeen",101],["lastSeen",undefined],["observedCacheHitRate",null],
  ]) {const bad=clone(s);bad[field]=value;assert.throws(()=>e.decideDetached(r,bad,100),/detached/);}
  const bad=clone(s);bad.hydrateEwma(0,2,.4);
  assert.throws(()=>e.decideDetached(r,bad,100),/detached/);
  assert.throws(()=>buildEngine().decideDetached(r,null,100),/detached|identity/);
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),fields(s));
  assert.equal(e.decisionCount,0);
});

test("existing stateless classifier behavior preserved separately",()=>{
  const e=buildEngine(null,undefined,null,IDENTITY);
  const clf={calls:0,classify(){this.calls++;return {workload:WorkloadClass.Chat,source:WorkloadSource.Classifier,confidence:.8,reason:"fixture"};}};
  e.resolver.classifier=clf;
  const r=req(SID,{workload:null,content:"a".repeat(8000)});
  const old=e.decide(r,100,null,false);
  assert.equal(clf.calls,1); assert.equal(old.workloadSource,WorkloadSource.Classifier);
  const detached=e.decideDetached(r,null,100);
  assert.equal(clf.calls,1); assert.equal(detached.workloadSource,WorkloadSource.Default);
});

test("forced migration only mutates scratch copy",()=>{
  const e=buildEngine(null,undefined,null,IDENTITY),clock={now:100};
  const c=new AffinityOutcomeCoordinator(SCOPE,{clock:()=>clock.now});
  const {issue,finish,decisions}=actualFlow(e,c,clock);
  finish(issue("one"));const snapshot=c.snapshot(SCOPE,REF),old=fields(snapshot);
  const r=req(decisions.at(-1)[0].sessionId,{pairs:[{model_id:"claude-haiku-class",backend_id:"anthropic"}]});
  for(let i=0;i<2;i++){
    const choice=e.decideDetached(r,snapshot,101);
    assert.equal(choice.switched,true);assert.equal(choice.backendId,"anthropic");
    assert.deepEqual(fields(snapshot),old);
  }
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),old);
});
