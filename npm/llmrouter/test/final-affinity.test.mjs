import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  FinalAffinityGuard, OutcomeLedger, OutcomeLedgerError, guardedFinalReceiptPayload,
  SessionPolicy, SessionStore, WorkloadClass, WorkloadSource,
} from "../dist/index.js";

const fixture = JSON.parse(readFileSync(
  new URL("../../../llmrouter/tests/fixtures/outcomes-v2.json", import.meta.url),"utf8"));
const scope = "tenant-a", key = "sid:tenant-owned-opaque-session";
const A = {model_id:"model-a",backend_id:"backend-a"};
const B = {model_id:"model-b",backend_id:"backend-b"};
const sameModelOtherBackend = {model_id:"model-a",backend_id:"backend-b"};

function makeSession(store, now, sessionKey=key, pair=A) {
  const session = new SessionPolicy(sessionKey,WorkloadClass.Chat,WorkloadSource.ExplicitTag,.9,
    pair.model_id,pair.backend_id,now);
  session.invalidatorsHash = "stable-fingerprint";
  session.prefixTokens = 2000;
  session.turnsSeen = 3;
  store.put(session,now);
  return session;
}
function setup({knowSession=true,pair=A,sessionTtl=30,guardTtl=60,maxGenerations=4}={}) {
  const now = {value:10};
  const store = new SessionStore(sessionTtl);
  const session = knowSession ? makeSession(store,now.value,key,pair) : null;
  const ledger = new OutcomeLedger({ttl_s:120,clock:()=>now.value});
  const guard = new FinalAffinityGuard(store,scope,ledger,{ttl_s:guardTtl,
    max_generations:maxGenerations,clock:()=>now.value});
  return {now,store,session,ledger,guard};
}
function issue(guard,requestId="gw-001",sessionKey=key) {
  return guard.issue(scope,{session_key:sessionKey,request_id:requestId,planned:A,
    authorized_pairs:[A,B,sameModelOtherBackend]});
}
function record(ledger,decision,{pair=A,event_id="attempt-event",attempt_id="upstream-attempt",...kw}={}) {
  const event = {...structuredClone(fixture.feedback),request_id:decision.request_id,
    decision_id:decision.decision_id,actual:pair,event_id,attempt_id,...kw};
  if (event.usage === null) delete event.usage;
  return ledger.record(scope,event);
}
function finalPayload(decision,{final_event_id="final-event",served_attempt_id="upstream-attempt",outcome="succeeded"}={}) {
  return {request_id:decision.request_id,decision_id:decision.decision_id,final_event_id,outcome,
    ...(outcome === "succeeded" ? {served_attempt_id} : {})};
}
function unchanged(s) {
  return [s.pinnedModel,s.pinnedBackend,s.pinnedAt,s.switchedAt,s.expiresAt,s.lastSeen,
    s.turnsSeen,s.prefixTokens,s.invalidatorsHash,s.strandedCount,s.workload,s.source,s.confidence];
}
function allState(s) { return [unchanged(s),...s.ewma,s.observedCacheHitRate]; }
function assertSkipped(result,status,session,before) {
  assert.equal(result.learning_status,status);
  assert.equal(result.learning_applied,false);
  assert.deepEqual(allState(session),before);
}
function reject(status,code,call) {
  assert.throws(call,e=>e instanceof OutcomeLedgerError && e.status===status && e.code===code);
}

test("fresh final learns from actual winner only, with no session touch",()=>{
  const {store,session,ledger,guard}=setup(), before=unchanged(session), d=issue(guard);
  assert(d.learning_ref && !JSON.stringify(d).includes(key));
  record(ledger,d,{pair:B,event_id:"hedge-event",attempt_id:"hedge",usage:{
    input_tokens:2000,output_tokens:100,cache_read_tokens:0,cache_write_tokens:0,cache_miss_tokens:2000,
  }});
  const selected=record(ledger,d);
  assert.equal(session.observedCacheHitRate,null);
  const payload=finalPayload(d), result=guard.finalize(scope,payload);
  assert.deepEqual(result.receipt.served_attempt,selected.event);
  assert.equal(result.learning_status,"applied");
  assert(result.learning_applied);
  assert.equal(session.observedCacheHitRate,.8);
  assert.equal(session.ewma[1],.3);
  assert.deepEqual(unchanged(session),before);
  assert.equal(store.size,1);
  assert.deepEqual(guardedFinalReceiptPayload(result),{replayed:false,learning_applied:true,learning_status:"applied"});
  assertSkipped(guard.finalize(scope,payload),"replayed",session,allState(session));
});

test("actual fallback can learn only if already the pinned pair",()=>{
  const {session,ledger,guard}=setup({pair:B}),d=issue(guard);
  assert.deepEqual(d.planned,A);
  record(ledger,d,{pair:B});
  assert(guard.finalize(scope,finalPayload(d)).learning_applied);
  assert.deepEqual([session.pinnedModel,session.pinnedBackend],[B.model_id,B.backend_id]);
  assert.equal(session.observedCacheHitRate,.8);
});

for (const actual of [B,sameModelOtherBackend]) {
  test(`different authorized pair does not repin or pollute EWMA: ${JSON.stringify(actual)}`,()=>{
    const {session,ledger,guard}=setup();
    session.recordUsage(9,1);
    const before=allState(session),d=issue(guard);
    record(ledger,d,{pair:actual});
    assertSkipped(guard.finalize(scope,finalPayload(d)),"route_mismatch",session,before);
  });
}

test("latest generation wins even if old final comes first",()=>{
  const {session,ledger,guard}=setup(),first=issue(guard,"gw-001"),second=issue(guard,"gw-002");
  assert.notEqual(first.learning_ref,second.learning_ref);
  record(ledger,first,{event_id:"first"});
  record(ledger,second,{event_id:"second"});
  assertSkipped(guard.finalize(scope,finalPayload(first,{final_event_id:"first-final"})),
    "stale_generation",session,allState(session));
  assert(guard.finalize(scope,finalPayload(second,{final_event_id:"second-final"})).learning_applied);
  assert.equal(session.ewma[1],.3);
});

test("distinct issued decision cannot reuse another generation token",()=>{
  const {session,ledger,guard}=setup(),d=issue(guard);
  const other=ledger.issue(scope,{request_id:"gw-002",planned:A,authorized_pairs:[A],learning_ref:d.learning_ref});
  record(ledger,other,{event_id:"other"});
  assertSkipped(guard.finalize(scope,finalPayload(other,{final_event_id:"other-final"})),
    "decision_mismatch",session,allState(session));
  record(ledger,d,{event_id:"correct"});
  assert(guard.finalize(scope,finalPayload(d,{final_event_id:"correct-final"})).learning_applied);
});

for (const [field,value] of [
  ["invalidatorsHash","new-fingerprint"],["turnsSeen",4],["prefixTokens",3000],
  ["pinnedBackend","backend-c"],["pinnedAt",11],["switchedAt",11],
]) {
  test(`untracked session mutation makes generation unsafe: ${field}`,()=>{
    const {session,ledger,guard}=setup(),d=issue(guard);
    record(ledger,d);
    session[field]=value;
    assertSkipped(guard.finalize(scope,finalPayload(d)),"session_changed",session,allState(session));
  });
}

test("other learning on session makes generation unsafe",()=>{
  const {session,ledger,guard}=setup(),d=issue(guard);
  record(ledger,d);
  session.recordUsage(1,9);
  assertSkipped(guard.finalize(scope,finalPayload(d)),"session_changed",session,allState(session));
});

for (const outcome of ["failed","cancelled"]) {
  test(`${outcome} final cannot learn even if upstream succeeded`,()=>{
    const {session,ledger,guard}=setup(),d=issue(guard);
    record(ledger,d);
    assertSkipped(guard.finalize(scope,finalPayload(d,{outcome})),"not_succeeded",session,allState(session));
  });
}

test("expired session is not refreshed",()=>{
  const {now,store,session,ledger,guard}=setup({sessionTtl:2}),d=issue(guard);
  record(ledger,d);
  now.value=13;
  assertSkipped(guard.finalize(scope,finalPayload(d)),"expired_session",session,allState(session));
  assert.equal(store.peek(key),session);
  assert.equal(session.expiresAt,12);
});

test("recreated or evicted session with same key is not updated",()=>{
  const {now,store,session:original,ledger,guard}=setup(),d=issue(guard);
  record(ledger,d);
  store.evict(key);
  const recreated=makeSession(store,now.value),old=allState(original);
  assertSkipped(guard.finalize(scope,finalPayload(d)),"unknown_session",recreated,allState(recreated));
  assert.deepEqual(allState(original),old);
});

test("unknown or expired before issue is not created or rebound",()=>{
  const {now,store,ledger,guard}=setup({knowSession:false}),d=issue(guard);
  assert.equal(d.learning_ref,undefined);
  assert.equal(store.size,0);
  record(ledger,d);
  assert.equal(guard.finalize(scope,finalPayload(d)).learning_status,"no_generation");
  assert.equal(store.size,0);
  const old=makeSession(store,now.value);
  now.value=old.expiresAt+1;
  const d2=issue(guard,"gw-002");
  assert.equal(d2.learning_ref,undefined);
  record(ledger,d2,{event_id:"second"});
  assertSkipped(guard.finalize(scope,finalPayload(d2,{final_event_id:"second-final"})),
    "no_generation",old,allState(old));
});

for (const [usage,status,rate] of [
  [null,"missing_usage",null],
  [{input_tokens:100,output_tokens:0,cache_read_tokens:0,cache_write_tokens:0},"no_cache_observation",null],
  [{input_tokens:100,output_tokens:0,cache_read_tokens:0,cache_write_tokens:0,cache_miss_tokens:0},"no_cache_observation",null],
  [{input_tokens:100,output_tokens:0,cache_read_tokens:0,cache_write_tokens:0,cache_miss_tokens:100},"applied",0],
  [{input_tokens:0,output_tokens:0,cache_read_tokens:0,cache_write_tokens:100},"applied",0],
  [{input_tokens:0,output_tokens:0,cache_read_tokens:100,cache_write_tokens:0,cache_miss_tokens:0},"applied",1],
]) {
  test(`absent usage vs real zero/full hit: ${JSON.stringify(usage)}`,()=>{
    const {session,ledger,guard}=setup(),d=issue(guard);
    record(ledger,d,{usage});
    const before=unchanged(session),result=guard.finalize(scope,finalPayload(d));
    assert.equal(result.learning_status,status);
    assert.equal(result.learning_applied,status==="applied");
    assert.equal(session.observedCacheHitRate,rate);
    assert.equal(session.ewma[1],rate===null?0:.3);
    assert.deepEqual(unchanged(session),before);
  });
}

test("ledger finalization owner cannot reapply replayed or fabricated receipt",()=>{
  const {session,ledger,guard}=setup(),d=issue(guard);
  record(ledger,d);
  const payload=finalPayload(d),receipt=ledger.finalize(scope,payload),before=allState(session);
  reject(400,"invalid_finalization",()=>guard.finalize(scope,{receipt,learning_applied:true}));
  assertSkipped(guard.finalize(scope,payload),"replayed",session,before);
});

test("wrong scope fails before any session learning",()=>{
  const {session,ledger,guard}=setup(),d=issue(guard);
  record(ledger,d);
  const before=allState(session);
  reject(404,"decision_not_found",()=>guard.finalize("tenant-b",finalPayload(d)));
  assert.deepEqual(allState(session),before);
  assert(guard.finalize(scope,finalPayload(d)).learning_applied);
});

test("guard capacity unbound decision and TTL without live eviction",()=>{
  const {now,store,session,ledger,guard}=setup({maxGenerations:1,guardTtl:2}),first=issue(guard);
  const secondSession=makeSession(store,now.value,"sid:another");
  const second=issue(guard,"gw-002","sid:another");
  assert.equal(second.learning_ref,undefined);
  record(ledger,first,{event_id:"first"});
  record(ledger,second,{event_id:"second"});
  assert(guard.finalize(scope,finalPayload(first,{final_event_id:"first-final"})).learning_applied);
  assertSkipped(guard.finalize(scope,finalPayload(second,{final_event_id:"second-final"})),
    "no_generation",secondSession,allState(secondSession));
  now.value=13;
  const third=issue(guard,"gw-003","sid:another");
  assert(third.learning_ref);
  record(ledger,third,{event_id:"third"});
  now.value=16;
  assertSkipped(guard.finalize(scope,finalPayload(third,{final_event_id:"third-final"})),
    "stale_generation",secondSession,allState(secondSession));
  assert.equal(session.observedCacheHitRate,.8);
});

test("explicit invalidate before non-guarded session use",()=>{
  const {session,ledger,guard}=setup(),d=issue(guard);
  guard.invalidate(scope,key);
  record(ledger,d);
  assertSkipped(guard.finalize(scope,finalPayload(d)),"stale_generation",session,allState(session));
});


test("concurrent final replays update EWMA once",async()=>{
  const {session,ledger,guard}=setup(),d=issue(guard);
  record(ledger,d);
  const payload=finalPayload(d),before=unchanged(session);
  const results=await Promise.all(Array.from({length:32},async()=>guard.finalize(scope,payload)));
  assert.equal(results.filter(r=>r.learning_applied).length,1);
  assert.equal(session.ewma[1],.3);
  assert.deepEqual(unchanged(session),before);
});

test("invalid guard clock after verified acceptance is not relearned",()=>{
  let now=10;
  const store=new SessionStore(30),session=makeSession(store,10);
  const ledger=new OutcomeLedger({ttl_s:120,clock:()=>10});
  const guard=new FinalAffinityGuard(store,scope,ledger,{clock:()=>now}),d=issue(guard);
  record(ledger,d);
  const before=allState(session);
  now=NaN;
  assertSkipped(guard.finalize(scope,finalPayload(d)),"clock_invalid",session,before);
  now=11;
  assertSkipped(guard.finalize(scope,finalPayload(d)),"replayed",session,before);
});

test("corrupted existing session key is not learned",()=>{
  const {session,ledger,guard}=setup(),d=issue(guard);
  record(ledger,d);
  session.sessionKey=[];
  assertSkipped(guard.finalize(scope,finalPayload(d)),"unknown_session",session,allState(session));
});
