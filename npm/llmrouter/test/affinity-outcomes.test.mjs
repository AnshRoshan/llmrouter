import test from "node:test";
import assert from "node:assert/strict";
import { AffinityOutcomeCoordinator, affinityFinalReceiptPayload, WorkloadClass, WorkloadSource } from "../dist/index.js";
import { SessionPolicy } from "../dist/affinity.js";

const SCOPE = "authenticated-tenant", REF = "a".repeat(64), REF2 = "b".repeat(64);
const PF = "pf2:" + "c".repeat(32), IV = "iv2:" + "d".repeat(32);
const A = {model_id:"model-a",backend_id:"backend-a"};
const B = {model_id:"model-b",backend_id:"backend-b"};
const USAGE = {input_tokens:20,output_tokens:2,cache_read_tokens:80,cache_write_tokens:0,cache_miss_tokens:20};

function make(options = {}) {
  const clock = {now:100};
  return [new AffinityOutcomeCoordinator(SCOPE,{clock:()=>clock.now,...options}),clock];
}
const selection = () => ({planned:A,authorized_pairs:[A,B],workload:WorkloadClass.Chat,
  source:WorkloadSource.ExplicitTag,confidence:.9,prefix_tokens:100});
function issue(c,rid,ref=REF,options={}) {
  const {scope=SCOPE,pf=PF,iv=IV,select=selection}=options;
  return c.issue(scope,{session_ref:ref,request_id:rid,prompt_fingerprint:pf,
    invalidators_hash:iv,select});
}
function attempt(d,actual=A,usage=USAGE,ident="1",outcome="succeeded") {
  const rid=d.decision.request_id;
  return {request_id:rid,decision_id:d.decision.decision_id,event_id:rid+"-event-"+ident,
    attempt_id:rid+"-attempt-"+ident,actual,outcome,...(usage === null ? {} : {usage})};
}
function final(d,ident="1",outcome="succeeded") {
  const rid=d.decision.request_id;
  return {request_id:rid,decision_id:d.decision.decision_id,final_event_id:rid+"-final",outcome,
    ...(outcome==="succeeded"?{served_attempt_id:rid+"-attempt-"+ident}:{})};
}
function delivered(c,d,actual=A,usage=USAGE,ident="1") {
  c.record(SCOPE,attempt(d,actual,usage,ident));
  return c.finalize(SCOPE,final(d,ident));
}
const rejected=(code,fn,status)=>assert.throws(fn,e=>e.code===code && (status===undefined || e.status===status));
const fields=s=>s===null?null:[s.sessionKey,s.pinnedModel,s.pinnedBackend,s.pinnedAt,s.turnsSeen,s.turnsSeenSemantics,
  s.invalidatorsHash,s.prefixTokens,s.expiresAt,s.lastSeen,s.observedCacheHitRate,s.ewma];
const close=(a,b)=>assert.ok(Math.abs(a-b)<1e-12, a+" != "+b);

test("bootstrap actual winner only and detached known session",()=>{
  const [c,clock]=make({session_ttl_s:20});
  let key;
  const d=issue(c,"r1",REF,{select:ctx=>{
    key=ctx.session_key; assert.equal(ctx.session,null); return selection();
  }});
  assert.equal(d.reused_session,false);
  assert.equal(c.snapshot(SCOPE,REF),null);
  assert.ok(key.startsWith("sid:aff2:") && !key.includes(REF));
  c.record(SCOPE,attempt(d,A)); c.record(SCOPE,attempt(d,B,USAGE,"2"));
  assert.equal(c.snapshot(SCOPE,REF),null);
  const f=c.finalize(SCOPE,final(d,"2"));
  assert.deepEqual(affinityFinalReceiptPayload(f),{replayed:false,status:"bootstrapped",
    turn_recorded:true,session_created:true,learning_status:"applied",learning_applied:true});
  const s=c.snapshot(SCOPE,REF),before=fields(s);
  assert.equal(s.pinnedModel,B.model_id); assert.equal(s.pinnedBackend,B.backend_id);
  assert.equal(s.turnsSeen,1); assert.equal(s.turnsSeenSemantics,"recorded");
  close(s.observedCacheHitRate,.8); assert.equal(s.invalidatorsHash,IV);
  assert.equal(s.expiresAt,120); assert.deepEqual(d.decision.planned,A);
  assert.equal(c.finalize(SCOPE,final(d,"2")).status,"replayed");
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),before);
  rejected("final_event_conflict",()=>c.finalize(SCOPE,final(d,"1")),409);
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),before);
  const select=ctx=>{
    assert.deepEqual(fields(ctx.session),before);
    assert.notEqual(ctx.session,s);
    assert.equal(ctx.session.sessionKey,key);
    ctx.session.pinnedModel="not-the-pin"; ctx.session.turnsSeen=999;
    ctx.session.recordUsage(0,999);
    return {...selection(),planned:B};
  };
  clock.now+=5;
  const d2=issue(c,"r2",REF,{select});
  assert.equal(d2.reused_session,true);
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),before);
  const zero={input_tokens:100,output_tokens:1,cache_read_tokens:0,cache_write_tokens:0,cache_miss_tokens:100};
  const f2=delivered(c,d2,B,zero),s2=c.snapshot(SCOPE,REF),after=fields(s2);
  assert.equal(f2.status,"recorded"); assert.equal(f2.learning_applied,true);
  assert.equal(f2.session_created,false); assert.equal(s2.turnsSeen,2);
  assert.equal(s2.expiresAt,125); close(s2.observedCacheHitRate,.168/.51);
  assert.equal(c.finalize(SCOPE,final(d2)).status,"replayed");
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),after);
  s2.turnsSeen=77;
  assert.equal(c.snapshot(SCOPE,REF).turnsSeen,2);
});


for (const method of ["recordUsage", "recordTurn"]) {
  test("failed warm derivation leaves the live session unchanged: " + method, () => {
    const [c, clock] = make({session_ttl_s:20});
    delivered(c, issue(c, "boot"), B);
    const before = c.snapshot(SCOPE, REF);
    clock.now = 105;
    const d = issue(c, "fault");
    const zero = {input_tokens:100,output_tokens:1,cache_read_tokens:0,
      cache_write_tokens:0,cache_miss_tokens:100};
    c.record(SCOPE, attempt(d, B, zero));
    const original = SessionPolicy.prototype[method], calls = [];
    try {
      SessionPolicy.prototype[method] = function (...args) {
        original.apply(this, args);
        calls.push([this.ewma[1], this.turnsSeen]);
        throw new Error("synthetic warm update failure");
      };
      assert.throws(() => c.finalize(SCOPE, final(d)), /synthetic warm update failure/);
    } finally {
      SessionPolicy.prototype[method] = original;
    }
    assert.equal(calls.length, 1);
    close(calls[0][0], .51);
    assert.equal(calls[0][1], method === "recordTurn" ? 2 : 1);
    assert.deepEqual(c.snapshot(SCOPE, REF), before); // all stored policy fields
    assert.deepEqual(affinityFinalReceiptPayload(c.finalize(SCOPE, final(d))),
      {replayed:true,status:"replayed",turn_recorded:false,session_created:false,
        learning_status:"not_applied",learning_applied:false});
    assert.deepEqual(c.snapshot(SCOPE, REF), before);

    // The accepted final is consumed, not reapplied. A fresh request applies
    // precisely one new sample against the original warm session.
    clock.now = 107;
    const fresh = issue(c, "after-fault");
    assert.equal(fresh.reused_session, true);
    assert.deepEqual(affinityFinalReceiptPayload(delivered(c, fresh, B, zero)),
      {replayed:false,status:"recorded",turn_recorded:true,session_created:false,
        learning_status:"applied",learning_applied:true});
    const [hits0,total0] = before.ewma, hits = .7 * hits0, total = .7 * total0 + .3;
    // The expected image starts from the detached pre-fault policy.
    Object.assign(before, {turnsSeen:2,lastSeen:107,lastSeenNow:107,expiresAt:127});
    before.hydrateEwma(hits, total, hits / total);
    assert.deepEqual(c.snapshot(SCOPE, REF), before);
  });
}

for(const [usage,expected,hit] of [
  [null,"missing_usage",null],
  [{input_tokens:20,output_tokens:2,cache_read_tokens:80,cache_write_tokens:0},"missing_cache_misses",null],
  [{input_tokens:0,output_tokens:0,cache_read_tokens:0,cache_write_tokens:0,cache_miss_tokens:0},"no_cache_observation",null],
  [{input_tokens:0,output_tokens:0,cache_read_tokens:100,cache_write_tokens:0,cache_miss_tokens:0},"applied",1],
  [{input_tokens:100,output_tokens:0,cache_read_tokens:0,cache_write_tokens:0,cache_miss_tokens:100},"applied",0],
  [{input_tokens:1,output_tokens:0,cache_read_tokens:80,cache_write_tokens:20},"applied",.8],
]) test("cache evidence missing vs known zero: "+expected+" "+hit,()=>{
  const [c]=make(),d=issue(c,"r"),f=delivered(c,d,A,usage),s=c.snapshot(SCOPE,REF);
  assert.equal(f.turn_recorded,true); assert.equal(f.learning_status,expected);
  assert.equal(f.learning_applied,expected==="applied"); assert.equal(s.turnsSeen,1);
  if(hit===null) assert.equal(s.observedCacheHitRate,null); else close(s.observedCacheHitRate,hit);

  // The same evidence classes on a warm pin preserve all other policy fields.
  const [warm, clock] = make({session_ttl_s:20});
  delivered(warm, issue(warm, "warm"));
  const before = warm.snapshot(SCOPE, REF);
  clock.now = 105;
  const next = delivered(warm, issue(warm, "next"), A, usage);
  assert.equal(next.status, "recorded"); assert.equal(next.turn_recorded, true);
  assert.equal(next.learning_status, expected);
  Object.assign(before, {turnsSeen:2,lastSeen:105,lastSeenNow:105,expiresAt:125});
  if (hit !== null) {
    const [hits0,total0] = before.ewma, hits = .7 * hits0 + .3 * hit, total = .7 * total0 + .3;
    before.hydrateEwma(hits, total, hits / total);
  }
  assert.deepEqual(warm.snapshot(SCOPE, REF), before);
});

test("failure cancel and known route mismatch never mutate",()=>{
  const [c,clock]=make();
  for(const outcome of ["failed","cancelled"]){
    const d=issue(c,outcome); c.record(SCOPE,attempt(d,B));
    const f=c.finalize(SCOPE,final(d,"1",outcome));
    assert.equal(f.status,"not_succeeded"); assert.equal(f.turn_recorded,false);
    assert.equal(c.snapshot(SCOPE,REF),null);
  }
  delivered(c,issue(c,"boot"),A);
  const s=fields(c.snapshot(SCOPE,REF)); clock.now++;
  const f=delivered(c,issue(c,"different"),B);
  assert.equal(f.status,"route_mismatch"); assert.equal(f.turn_recorded,false);
  assert.equal(f.learning_applied,false);
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),s);
  rejected("session_identity_mismatch",()=>issue(c,"drift",REF,{iv:"iv2:"+"e".repeat(32)}),409);
  rejected("session_identity_mismatch",()=>issue(c,"drift",REF,{pf:"pf2:"+"e".repeat(32)}),409);
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),s);
});

test("one pending request and exact pair ledger validation",()=>{
  const [c]=make(),d=issue(c,"r1");
  rejected("request_already_issued",()=>issue(c,"r1"),409);
  rejected("request_already_issued",()=>issue(c,"r1",REF2),409);
  rejected("session_busy",()=>issue(c,"r2"),409);
  rejected("unauthorized_pair",()=>c.record(SCOPE,attempt(d,{model_id:"other",backend_id:"other"})),409);
  assert.throws(()=>c.finalize(SCOPE,final(d)));
  rejected("session_busy",()=>issue(c,"r2"),409);
  assert.equal(delivered(c,d).turn_recorded,true);
  rejected("request_already_issued",()=>issue(c,"r1"),409);
  assert.equal(issue(c,"r2").reused_session,true);
});

test("simultaneous scheduled plans issue only one",async()=>{
  const [c]=make();
  const call=rid=>Promise.resolve().then(()=>issue(c,rid)).catch(e=>e.code);
  const rows=await Promise.all([call("parallel-1"),call("parallel-2")]);
  assert.equal(rows.filter(r=>r==="session_busy").length,1);
  assert.equal(rows.filter(r=>typeof r!=="string").length,1);
});

test("pending expiry late final cannot mutate a newer generation",()=>{
  const [c,clock]=make({pending_ttl_s:2,decision_ttl_s:10});
  const old=issue(c,"old"); clock.now+=3; const fresh=issue(c,"new");
  const stale=delivered(c,old,B);
  assert.equal(stale.status,"stale_generation"); assert.equal(stale.turn_recorded,false);
  assert.equal(c.snapshot(SCOPE,REF),null);
  assert.equal(delivered(c,fresh,A).session_created,true);
  const s=fields(c.snapshot(SCOPE,REF));
  assert.equal(c.finalize(SCOPE,final(old)).status,"replayed");
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),s);
  clock.now+=10;
  rejected("decision_not_found",()=>c.finalize(SCOPE,final(old)),404);
  assert.equal(issue(c,"old").reused_session,true);
});

test("known session expired before final cannot bootstrap",()=>{
  const [c,clock]=make({session_ttl_s:3,pending_ttl_s:5,decision_ttl_s:10});
  delivered(c,issue(c,"boot")); clock.now++;
  const d=issue(c,"known"); clock.now+=3;
  const f=delivered(c,d);
  assert.equal(f.status,"expired_session"); assert.equal(f.turn_recorded,false);
  assert.equal(c.snapshot(SCOPE,REF),null);
});

for(const [bound,expected] of [
  ["max_sessions","affinity_session_capacity"],
  ["max_pending","affinity_pending_capacity"],
  ["max_decisions","ledger_capacity"],
]) test("capacity rejects without live eviction: "+bound,()=>{
  const [c,clock]=make({[bound]:1,session_ttl_s:3,pending_ttl_s:5,decision_ttl_s:10});
  const d=issue(c,"first");
  rejected(expected,()=>issue(c,"other",REF2),503);
  assert.equal(delivered(c,d).session_created,true);
  if(bound!=="max_pending") rejected(expected,()=>issue(c,"other",REF2),503);
  assert.equal(c.snapshot(SCOPE,REF).turnsSeen,1);
  clock.now+=11;
  assert.equal(issue(c,"other",REF2).reused_session,false);
  assert.equal(c.snapshot(SCOPE,REF),null);
});

test("selector error detached reentrant and rejected plan no binding",()=>{
  const [c,clock]=make();
  delivered(c,issue(c,"boot")); const s=fields(c.snapshot(SCOPE,REF));
  assert.throws(()=>issue(c,"retry",REF,{select:ctx=>{ctx.session.turnsSeen=99;throw new Error("fixture");}}),/fixture/);
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),s);
  rejected("affinity_reentrant_selection",()=>issue(c,"retry",REF,{select:()=>c.snapshot(SCOPE,REF)}),409);
  rejected("invalid_plan",()=>issue(c,"retry",REF,{select:()=>({...selection(),authorized_pairs:[B]})}),400);
  assert.deepEqual(fields(c.snapshot(SCOPE,REF)),s);
  assert.equal(issue(c,"retry").reused_session,true);
  clock.now=NaN; rejected("affinity_clock_invalid",()=>c.snapshot(SCOPE,REF),503);
  clock.now=99; rejected("affinity_clock_invalid",()=>c.snapshot(SCOPE,REF),503);
  clock.now=101; assert.deepEqual(fields(c.snapshot(SCOPE,REF)),s);
});

test("scope and opaque identity validation",()=>{
  const [c]=make();
  rejected("decision_not_found",()=>issue(c,"r",REF,{scope:"other"}),404);
  rejected("invalid_session_reference",()=>issue(c,"r","raw-customer-id"),400);
  rejected("invalid_session_reference",()=>issue(c,"r",REF+"\n"),400);
  rejected("invalid_affinity_plan",()=>issue(c,"r",REF,{pf:"legacy-hash"}),400);
  delivered(c,issue(c,"r"));
  const c2=new AffinityOutcomeCoordinator("other");
  assert.equal(c2.snapshot("other",REF),null);
  rejected("decision_not_found",()=>c.snapshot("other",REF),404);
});

test("selector pair collection snapshotted and replay attempt is not learning",()=>{
  const [c]=make(),pairs=[A,B];
  const d=issue(c,"r",REF,{select:()=>({...selection(),authorized_pairs:pairs})});
  pairs.splice(0,pairs.length,{model_id:"other",backend_id:"other"});
  const x=attempt(d,B);
  assert.equal(c.record(SCOPE,x).should_forward,true);
  assert.equal(c.record(SCOPE,x).replayed,true);
  assert.equal(c.snapshot(SCOPE,REF),null);
  assert.equal(c.finalize(SCOPE,final(d)).session_created,true);
  assert.equal(c.snapshot(SCOPE,REF).pinnedModel,B.model_id);
});
