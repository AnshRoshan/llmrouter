import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { OutcomeLedger, OutcomeLedgerError, normalizeFinalOutcome, finalReceiptPayload } from "../dist/index.js";

const fixture = JSON.parse(readFileSync(
  new URL("../../../llmrouter/tests/fixtures/outcomes-v2.json", import.meta.url), "utf8"));
const scope = "tenant-a";

function issue(ledger, s = scope, requestId = fixture.plan.request_id) {
  return ledger.issue(s, { ...fixture.plan, request_id:requestId });
}
function attempt(decision, overrides = {}) {
  return {...structuredClone(fixture.feedback), request_id:decision.request_id,
    decision_id:decision.decision_id,...overrides};
}
function final(decision, overrides = {}) {
  return {...structuredClone(fixture.finalization), request_id:decision.request_id,
    decision_id:decision.decision_id,...overrides};
}
function reject(status, code, call) {
  assert.throws(call, (e) => e instanceof OutcomeLedgerError && e.status === status && e.code === code);
}

test("authoritative hedge winner references actual usage; late reports accepted", () => {
  const ledger = new OutcomeLedger(), d = issue(ledger);
  const a = ledger.record(scope, attempt(d, {
    event_id:"primary-event", attempt_id:"primary-attempt", actual:d.planned, outcome:"succeeded",
  }));
  const b = ledger.record(scope, attempt(d));
  assert(a.should_forward && b.should_forward);
  const event = final(d), receipt = ledger.finalize(scope, event);
  assert(receipt.should_forward && !receipt.replayed);
  assert.deepEqual(receipt.final, event);
  assert.deepEqual(receipt.served_attempt, b.event);
  assert.notDeepEqual(receipt.served_attempt.actual, receipt.decision.planned);
  assert.equal(receipt.served_attempt.usage.cache_read_tokens, 8000);
  assert.equal(receipt.decision.learning_ref, d.learning_ref);
  assert.equal(ledger.record(scope, attempt(d, {
    event_id:"late-event", attempt_id:"late-attempt", actual:d.planned, outcome:"succeeded",
  })).should_forward, true);
  const replay = ledger.finalize(scope, normalizeFinalOutcome(Object.fromEntries(Object.entries(event).reverse())));
  assert(replay.replayed && !replay.should_forward);
  assert.deepEqual(finalReceiptPayload(replay), {replayed:true});
  assert.deepEqual(replay.served_attempt, b.event);
  assert.throws(() => { receipt.served_attempt.usage.input_tokens = 0; }, TypeError);
  reject(409, "final_event_conflict", () => ledger.finalize(scope, {...event, served_attempt_id:"primary-attempt"}));
  reject(409, "request_final_conflict", () => ledger.finalize(scope, {...event, final_event_id:"another-final"}));
});

test("reordered missing/unsuccessful attempt does not reserve finalization", () => {
  const ledger = new OutcomeLedger(), d = issue(ledger), event = final(d);
  reject(409, "served_attempt_not_found", () => ledger.finalize(scope, event));
  ledger.record(scope, attempt(d, {event_id:"failed-event",attempt_id:"failed-attempt",outcome:"failed"}));
  reject(409, "served_attempt_not_successful", () => ledger.finalize(scope, {...event,served_attempt_id:"failed-attempt"}));
  const sibling = issue(ledger);
  ledger.record(scope, attempt(sibling, {event_id:"sibling-event",attempt_id:"sibling-attempt"}));
  reject(409, "served_attempt_not_found", () => ledger.finalize(scope, {...event,served_attempt_id:"sibling-attempt"}));
  ledger.record(scope, attempt(d));
  assert.equal(ledger.finalize(scope, event).should_forward, true);
});

for (const outcome of ["failed","cancelled"]) {
  test(`no winner when delivery ${outcome}, even if upstream succeeded`, () => {
    const ledger = new OutcomeLedger(), d = issue(ledger);
    ledger.record(scope, attempt(d));
    const event = final(d, {outcome});
    reject(400, "invalid_finalization", () => ledger.finalize(scope, event));
    delete event.served_attempt_id;
    const receipt = ledger.finalize(scope, event);
    assert(receipt.should_forward);
    assert.equal(receipt.served_attempt, undefined);
    assert.deepEqual(receipt.final, event);
    assert(ledger.finalize(scope, event).replayed);
    reject(409, "final_event_conflict", () => ledger.finalize(scope, final(d)));
  });
}

test("final ID unique within scope and bound to original request", () => {
  const ledger = new OutcomeLedger(), d = issue(ledger), d2 = issue(ledger, scope, "gw-002");
  ledger.record(scope, attempt(d));
  ledger.record(scope, attempt(d2, {event_id:"event-gw2"}));
  const event = final(d);
  reject(409, "request_conflict", () => ledger.finalize(scope, {...event, request_id:"not-gw-001"}));
  reject(404, "decision_not_found", () => ledger.finalize("tenant-b", event));
  reject(404, "decision_not_found", () => ledger.finalize(scope, {...event,decision_id:"unknown"}));
  ledger.finalize(scope, event);
  reject(409, "final_event_conflict", () => ledger.finalize(scope, final(d2)));
  const other = issue(ledger, "tenant-b");
  ledger.record("tenant-b", attempt(other));
  assert(ledger.finalize("tenant-b", final(other)).should_forward);
  assert(ledger.finalize(scope, final(d2,{final_event_id:"event-gw2"})).should_forward);
});

test("request final reservation survives earlier decision expiry", () => {
  let now = 0;
  const ledger = new OutcomeLedger({ttl_s:5, clock:()=>now}), first = issue(ledger);
  ledger.record(scope, attempt(first));
  const firstEvent = final(first);
  ledger.finalize(scope, firstEvent);
  now = 4;
  const sibling = issue(ledger);
  ledger.record(scope, attempt(sibling,{event_id:"event-sibling"}));
  reject(409, "request_final_conflict", () => ledger.finalize(scope, final(sibling,{final_event_id:"new-id"})));
  now = 5;
  reject(404, "decision_not_found", () => ledger.finalize(scope, firstEvent));
  assert.equal(ledger.entries.has(first.decision_id), false);
  reject(409, "request_final_conflict", () => ledger.finalize(scope, final(sibling,{final_event_id:"new-id"})));
  const other = issue(ledger,scope,"gw-002");
  ledger.record(scope, attempt(other,{event_id:"event-other"}));
  reject(409, "final_event_conflict", () => ledger.finalize(scope, final(other)));
  now = 9;
  assert(ledger.finalize(scope, final(other)).should_forward);
  reject(404, "decision_not_found", () => new OutcomeLedger().finalize(scope, firstEvent));
  assert(ledger.requests.size <= ledger.entries.size);
  assert(ledger.finalEventIndex.size <= ledger.requests.size);
  now = 11;
  reject(404, "decision_not_found", () => ledger.finalize(scope, final(other)));
  assert.equal(ledger.requests.size, 0);
  assert.equal(ledger.finalEventIndex.size, 0);
});

test("final replay is committed before application", async () => {
  const ledger = new OutcomeLedger(), d = issue(ledger);
  ledger.record(scope, attempt(d));
  const event = final(d);
  const results = await Promise.all(Array.from({length:32}, async () => ledger.finalize(scope, event)));
  assert.equal(results.filter((r) => r.should_forward).length, 1);
  assert.equal(ledger.finalize(scope,event).should_forward, false);
});

for (const override of [
  {outcome:"unknown"}, {outcome:"failed"}, {outcome:"cancelled"},
  {served_attempt_id:null}, {served_attempt_id:12}, {final_event_id:"x".repeat(129)},
  {decision_id:null}, {request_id:"bad id"}, {actual:{model_id:"x",backend_id:"y"}},
  {usage:{}}, {prompt:"private"},
]) {
  test(`invalid finalization: ${JSON.stringify(override)}`, () => {
    const ledger = new OutcomeLedger(), d = issue(ledger);
    ledger.record(scope, attempt(d));
    reject(400,"invalid_finalization",() => ledger.finalize(scope, final(d, override)));
    assert(ledger.finalize(scope, final(d)).should_forward);
  });
}

test("success requires served attempt ID", () => {
  const ledger = new OutcomeLedger(), d = issue(ledger), event = final(d);
  delete event.served_attempt_id;
  reject(400, "invalid_finalization", () => ledger.finalize(scope, event));
});

test("finalization does not evict live decision or reopen capacity", () => {
  const ledger = new OutcomeLedger({max_decisions:1}), d = issue(ledger);
  ledger.record(scope, attempt(d));
  ledger.finalize(scope, final(d));
  reject(503, "ledger_capacity", () => issue(ledger));
  assert(ledger.finalize(scope, final(d)).replayed);
});

test("finalization fails closed on invalid clock without reserving result", () => {
  let now = 10;
  const ledger = new OutcomeLedger({clock:()=>now,ttl_s:5}), d = issue(ledger);
  ledger.record(scope,attempt(d));
  const event = final(d);
  now = NaN;
  reject(503,"ledger_clock_invalid",() => ledger.finalize(scope,event));
  now = 11;
  assert(ledger.finalize(scope,event).should_forward);
  now = 10.5;
  reject(503,"ledger_clock_invalid",() => ledger.finalize(scope,event));
  now = 12;
  assert(ledger.finalize(scope,event).replayed);
});
