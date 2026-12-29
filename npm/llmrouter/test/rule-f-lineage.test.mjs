/** A known Rule F invalidation retires incompatible measured cache history. */
import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {parseFleet, PolicyEngine, RoutingRequest, identityConfig} from "../dist/index.js";

const fixture = JSON.parse(readFileSync(new URL(
  "../../../llmrouter/tests/fixtures/rule-f-lineage.json", import.meta.url), "utf8"));
const expected = fixture.expected;
const usage = r => ({cacheReadTokens:r.cache_read_tokens,cacheWriteTokens:r.cache_write_tokens});
const hit = usage(fixture.hit), miss = usage(fixture.miss);
const close = (a,b) => assert.ok(Math.abs(a-b)<1e-12, a + " != " + b);

function make(identity) {
  const {prices,backends}=parseFleet(fixture.fleet);
  return new PolicyEngine(prices,backends,undefined,undefined,null,null,identity);
}
function request(identity, sid="case", changed=false, backend="b") {
  return RoutingRequest.fromPayload({
    messages:[{role:"system",content:"s".repeat(fixture.system_chars)},
      {role:"user",content:fixture.user_text}],
    workload:"chat",session_id:sid,expected_gap_s:fixture.gap_s,
    tools:changed?fixture.new_tools:fixture.old_tools,
    constraints:{require_tools:true,allowed_pairs:[{model_id:"fixture",backend_id:backend}]},
  },identity);
}
function image(engine,req) {
  const s=engine.sessions.peek(req.stickyKey());
  return [...s.ewma,s.observedCacheHitRate];
}
function expectImage(e,r,h,w,observed) {
  const [hits,total,rate]=image(e,r);
  close(hits,h);close(total,w);
  if(observed===null) assert.equal(rate,null); else close(rate,observed);
}
function nonCache(s) {
  return [s.sessionKey,s.pinnedModel,s.pinnedBackend,s.pinnedAt,s.switchedAt,
    s.expiresAt,s.turnsSeen,s.strandedCount];
}
const driftFlag=d=>d.reasons.some(reason=>reason.includes("Rule F"));

for(const id of [identityConfig("legacy-v1"),identityConfig("canonical-v2","rule-f-fixture")]) {
  test(id.scheme+": known Rule F drift discards only incompatible measured cache history",()=>{
    const e=make(id),old=request(id),next=request(id,"case",true),control=request(id,"control",true);
    assert.equal(old.stickyKey(),next.stickyKey());
    assert.notEqual(old.invalidatorsFingerprint(),next.invalidatorsFingerprint());
    for(let i=0;i<2;i++)e.recordDecision(old,e.decide(old),hit);
    assert.equal(e.decide(old).candidates[0].affinity,1);
    expectImage(e,old,.51,.51,1);
    const s=e.sessions.peek(old.stickyKey()),before=nonCache(s);
    const drift=e.decide(next);
    assert(driftFlag(drift));
    assert.deepEqual([drift.modelId,drift.backendId],["fixture","b"]);
    assert.equal(drift.candidates[0].affinity,0);
    close(drift.candidates[0].costUsd,expected.new_cold_cost_usd);
    expectImage(e,next,0,0,null);
    assert.equal(s.invalidatorsHash,next.invalidatorsFingerprint());
    assert.deepEqual(nonCache(s),before);

    const preview=e.decide(next);
    assert(!driftFlag(preview));
    assert.equal(preview.candidates[0].affinity,expected.prior);
    close(preview.candidates[0].costUsd,expected.new_prior_cost_usd);
    expectImage(e,next,0,0,null);
    assert.deepEqual(nonCache(s),before);

    // Completed known-pair synthetic legacy samples, not v2 final receipts.
    e.recordDecision(next,drift,miss);
    expectImage(e,next,0,.3,0);
    const afterOne=e.decide(next);
    assert.equal(afterOne.candidates[0].affinity,expected.prior);
    e.recordDecision(next,afterOne,miss);
    const learned=e.decide(next);
    expectImage(e,next,0,.51,0);
    assert.equal(learned.candidates[0].affinity,0);
    assert.equal(s.turnsSeen,4);
    for(let i=0;i<2;i++)e.recordDecision(control,e.decide(control),miss);
    const fresh=e.decide(control);
    expectImage(e,control,0,.51,0);
    assert.equal(learned.candidates[0].costUsd,fresh.candidates[0].costUsd);
    close(learned.candidates[0].costUsd,expected.new_cold_cost_usd);
  });

  test(id.scheme+": Rule F keeps unknown baseline and unlearned prior contract",()=>{
    const e=make(id),old=request(id,"unknown"),next=request(id,"unknown",true);
    for(let i=0;i<2;i++)e.recordDecision(old,e.decide(old),hit);
    const s=e.sessions.peek(old.stickyKey());
    // Historical snapshots without an invalidator fingerprint are not a
    // known mismatch. Keep the existing adoption behavior.
    s.invalidatorsHash=null;
    const adopted=e.decide(next);
    assert(!driftFlag(adopted));
    assert.equal(s.invalidatorsHash,next.invalidatorsFingerprint());
    assert.equal(adopted.candidates[0].affinity,1);
    expectImage(e,next,.51,.51,1);

    const empty=request(id,"unlearned"),changed=request(id,"unlearned",true);
    e.recordDecision(empty,e.decide(empty));
    expectImage(e,empty,0,0,null);
    const drift=e.decide(changed);
    assert(driftFlag(drift));
    assert.equal(drift.candidates[0].affinity,0);
    assert.equal(e.decide(changed).candidates[0].affinity,expected.prior);
    expectImage(e,changed,0,0,null);
  });

  test(id.scheme+": Rule F discards old identity before strict pair change records",()=>{
    const e=make(id),old=request(id),next=request(id,"case",true,"c");
    for(let i=0;i<2;i++)e.recordDecision(old,e.decide(old),hit);
    const d=e.decide(next);
    assert(driftFlag(d));
    assert.deepEqual(d.candidates.map(c=>[c.modelId,c.backendId,c.affinity,c.switchCostUsd]),
      [["fixture","c",0,0]]);
    const s=e.sessions.peek(old.stickyKey());
    assert.equal(s.pinnedBackend,"b");assert.equal(s.turnsSeen,2);
    expectImage(e,next,0,0,null);
    e.recordDecision(next,d);
    assert.equal(s.pinnedBackend,"c");assert.equal(s.turnsSeen,3);
    expectImage(e,next,0,0,null);
  });
}
