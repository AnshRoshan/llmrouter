/** Forced cross-model failover preserves the ranked eligible pair. */
import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {BackendRegistry, BackendSpec, PriceRegistry, PolicyEngine, RoutingRequest,
  AffinityOutcomeCoordinator, identityConfig} from "../dist/index.js";

const F=JSON.parse(readFileSync(new URL(
  "../../../llmrouter/tests/fixtures/forced-model-failover.json",import.meta.url),"utf8"));
const OLD=F.old_model,TARGET=F.target_model,SHARED=F.shared_backend,CHEAP=F.cheap_backend;
const IDS=[identityConfig("legacy-v1"),identityConfig("canonical-v2","forced-failover-fixture")];
const pair=(model_id,backend_id)=>({model_id,backend_id});
function engine(identity) {
  return new PolicyEngine(new PriceRegistry(),new BackendRegistry([
    new BackendSpec(SHARED,{models:[OLD,TARGET]}),
    new BackendSpec(CHEAP,{models:[TARGET],costFactor:F.cheap_factor}),
  ]),undefined,undefined,null,null,identity);
}
function request(identity,sid,pairs,{cap=null,targetOnly=false,models=[]}={}) {
  return RoutingRequest.fromPayload({
    messages:[{role:"system",content:"s".repeat(F.system_chars)},{role:"user",content:F.user_text}],
    workload:"chat",session_id:sid,expected_gap_s:F.gap_s,expected_turns:F.turns,
    constraints:{...(pairs===null?{}:{allowed_pairs:pairs}),allowed_models:targetOnly?[TARGET]:models,max_cost_usd:cap},
  },identity);
}
function assertRanked(d,backends) {
  assert.deepEqual(d.candidates.map(c=>[c.modelId,c.backendId]),backends.map(b=>[TARGET,b]));
  for(const c of d.candidates) assert.ok(Math.abs(c.costUsd-F.target_costs_usd[c.backendId])<1e-12);
}
for(const identity of IDS) for(const row of F.cases) {
  test(identity.scheme+": "+row.id,()=>{
    const e=engine(identity),first=request(identity,"stable",[pair(row.initial_model==="old"?OLD:TARGET,SHARED)]);
    const initial=e.decide(first);e.recordDecision(first,initial,{cacheReadTokens:90,cacheWriteTokens:10});
    const s=e.sessions.peek(first.stickyKey());
    s.switchedAt=s.lastSeen; // valid previous migration lock
    const pairs=row.target.map(b=>pair(TARGET,b));
    if(row.old_pair_allowed) pairs.push(pair(OLD,SHARED));
    const next=request(identity,"stable",pairs,{cap:row.cap,targetOnly:row.target_model_only});
    const fields=x=>[x.pinnedModel,x.pinnedBackend,x.turnsSeen,x.expiresAt];
    const before=fields(s),learned=[...s.ewma,s.observedCacheHitRate];
    [.27,.3,.9].forEach((v,i)=>assert.ok(Math.abs(v-learned[i])<1e-12));
    const d=e.decide(next);
    assertRanked(d,row.ranked??row.target);
    assert(d.reusedSession&&!d.stranded);
    assert.deepEqual([d.modelId,d.backendId,d.switched],[TARGET,row.chosen,row.switched]);
    assert.deepEqual(fields(s),before);
    assert.deepEqual([...s.ewma,s.observedCacheHitRate],learned);
    e.recordDecision(next,d);
    const after=e.sessions.peek(next.stickyKey());
    assert.deepEqual([after.pinnedModel,after.pinnedBackend,after.turnsSeen],[TARGET,row.chosen,before[2]+1]);
    assert.deepEqual([...after.ewma,after.observedCacheHitRate],
      before[0]===TARGET&&before[1]===row.chosen?learned:[0,0,null]);
  });
}
for(const identity of IDS) {
  test(identity.scheme+": eligible old model with lock still uses viable stay pair",()=>{
    const e=engine(identity),first=request(identity,"locked",[pair(OLD,SHARED)]);
    e.recordDecision(first,e.decide(first));
    const s=e.sessions.peek(first.stickyKey());s.switchedAt=s.lastSeen;
    e.backends.health(SHARED).ewmaLatencyMs=10000;
    const d=e.decide(request(identity,"locked",[pair(OLD,SHARED),pair(TARGET,CHEAP),pair(TARGET,SHARED)]));
    assert.deepEqual([d.candidates[0].modelId,d.candidates[0].backendId],[TARGET,CHEAP]);
    assert.deepEqual([d.modelId,d.backendId,d.switched,d.stranded],[OLD,SHARED,false,false]);
    assert(d.reasons.some(reason=>reason.includes("no-oscillation")));
  });
}

for(const [scheme,sid] of Object.entries(F.legacy_outage_sessions)) {
  test(scheme+": legacy omitted pairs forced health outage uses ranked target",()=>{
    const identity=scheme==="legacy-v1"?identityConfig(scheme):identityConfig(scheme,F.legacy_outage_namespace);
    const e=new PolicyEngine(new PriceRegistry(),new BackendRegistry([
      new BackendSpec("old-only",{models:[OLD]}),
      new BackendSpec(CHEAP,{models:[TARGET],costFactor:F.cheap_factor}),
      new BackendSpec("expensive",{models:[TARGET]}),
    ]),undefined,undefined,null,null,identity);
    const first=request(identity,sid,null,{models:[OLD]});e.recordDecision(first,e.decide(first));
    const s=e.sessions.peek(first.stickyKey());assert.deepEqual([s.pinnedModel,s.pinnedBackend],[OLD,"old-only"]);
    s.switchedAt=s.lastSeen;
    e.backends.health("old-only").recordFailure("synthetic outage",60);
    const next=request(identity,sid,null);
    assert.equal(next.constraints.allowedPairs,undefined);
    const d=e.decide(next);
    assert.deepEqual(d.candidates.map(v=>[v.modelId,v.backendId]),[[TARGET,CHEAP],[TARGET,"expensive"]]);
    assert.ok(Math.abs(d.candidates[0].costUsd-F.target_costs_usd[CHEAP])<1e-12);
    assert.ok(Math.abs(d.candidates[1].costUsd-F.target_costs_usd[SHARED])<1e-12);
    assert.deepEqual([d.modelId,d.backendId,d.switched,d.stranded],[TARGET,CHEAP,true,false]);
    e.recordDecision(next,d);
    assert.deepEqual([s.pinnedModel,s.pinnedBackend],[TARGET,CHEAP]);
  });
}

test("actual coordinator final then detached forced model plan",()=>{
  const identity=IDS[1],e=engine(identity),scope="trusted-scope",ref="a".repeat(64);
  const clock={now:100},c=new AffinityOutcomeCoordinator(scope,{clock:()=>clock.now});
  const template=request(identity,"stable-reference",[pair(OLD,SHARED)]),decisions=[];
  const issue=(rid,pairs)=>c.issue(scope,{
    session_ref:ref,request_id:rid,prompt_fingerprint:template.promptFingerprint(),
    invalidators_hash:template.invalidatorsFingerprint(),select:ctx=>{
      const req=request(identity,ctx.session_key.slice(4),pairs),d=e.decideDetached(req,ctx.session,clock.now);
      decisions.push([req,d,ctx.session]);
      return {planned:pair(d.modelId,d.backendId),authorized_pairs:d.candidates.map(v=>pair(v.modelId,v.backendId)),
        workload:d.workload,source:d.workloadSource,confidence:d.workloadConfidence,prefix_tokens:e.estimatePrefixTokens(req)};
    },
  }).decision;
  const old=issue("first",[pair(OLD,SHARED)]);
  c.record(scope,{request_id:"first",decision_id:old.decision_id,event_id:"first-event",
    attempt_id:"first-attempt",actual:pair(OLD,SHARED),outcome:"succeeded",
    usage:{input_tokens:1200,output_tokens:10,cache_read_tokens:800,cache_write_tokens:0,cache_miss_tokens:1200}});
  const final=c.finalize(scope,{request_id:"first",decision_id:old.decision_id,
    final_event_id:"first-final",outcome:"succeeded",served_attempt_id:"first-attempt"});
  assert(final.session_created&&final.turn_recorded);
  clock.now++;
  const saved=c.snapshot(scope,ref),before=JSON.stringify(saved);
  const plan=issue("second",[pair(TARGET,CHEAP),pair(TARGET,SHARED)]),[req,d,snapshot]=decisions.at(-1);
  assertRanked(d,[CHEAP,SHARED]);
  assert(d.candidates.every(v=>v.affinity===0));
  assert(d.reusedSession&&d.switched&&!d.stranded);
  assert.deepEqual([d.modelId,d.backendId],[TARGET,CHEAP]);
  assert.deepEqual(plan.planned,pair(TARGET,CHEAP));
  assert.deepEqual(plan.authorized_pairs,[pair(TARGET,CHEAP),pair(TARGET,SHARED)]);
  const cold=e.decideDetached(req,null,clock.now);
  assert(cold.backendId===CHEAP&&!cold.reusedSession);
  assert.equal(JSON.stringify(snapshot),before);
  assert.equal(JSON.stringify(saved),before);
  assert.equal(JSON.stringify(c.snapshot(scope,ref)),before);
  assert.equal(e.sessions.size,0);
});
