/** Same v2 wire fixture/behavior as Python tests/test_outcomes.py. */
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { OutcomeLedger, OutcomeLedgerError, normalizeFeedbackEvent, feedbackReceiptPayload } from "../dist/index.js";

const fixture = JSON.parse(readFileSync(
  new URL("../../../llmrouter/tests/fixtures/outcomes-v2.json", import.meta.url), "utf8"));
const scope = "tenant-a";

function issue(ledger, s = scope, requestId = fixture.plan.request_id) {
  return ledger.issue(s, { ...fixture.plan, request_id: requestId });
}

function feedback(decision, overrides = {}) {
  return {
    ...structuredClone(fixture.feedback), request_id: decision.request_id,
    decision_id: decision.decision_id, ...overrides,
  };
}

function reject(status, code, call) {
  assert.throws(call, (e) => e instanceof OutcomeLedgerError && e.status === status && e.code === code);
}

test("authorized fallback and exact replay", () => {
  const ledger = new OutcomeLedger(), decision = issue(ledger), event = feedback(decision);
  const failed = ledger.record(scope, feedback(decision, {
    event_id: "event-1", attempt_id: "attempt-1", outcome: "failed", actual: decision.planned,
  }));
  assert.equal(failed.should_forward, true);
  assert.equal(failed.replayed, false);
  const receipt = ledger.record(scope, event);
  assert.equal(receipt.should_forward, true);
  assert.equal(receipt.replayed, false);
  assert.deepEqual(receipt.event, event);
  assert.notDeepEqual(receipt.decision.planned, receipt.event.actual);
  assert.equal(receipt.decision.learning_ref, "session-generation-17");
  const reversed = Object.fromEntries(Object.entries(event).reverse());
  const replayed = ledger.record(scope, normalizeFeedbackEvent(reversed));
  assert.equal(replayed.should_forward, false);
  assert.deepEqual(feedbackReceiptPayload(replayed), { replayed: true });
  assert.deepEqual(replayed.event, receipt.event);
});

test("fresh receipt is committed before application", async () => {
  const ledger = new OutcomeLedger(), decision = issue(ledger), event = feedback(decision);
  const results = await Promise.all(Array.from({length: 32}, async () => ledger.record(scope, event)));
  assert.equal(results.filter((r) => r.should_forward).length, 1);
  assert.equal(ledger.record(scope, event).should_forward, false);
  assert.throws(() => { results[0].event.usage.input_tokens = 0; }, TypeError);
  assert.throws(() => { decision.authorized_pairs[0].model_id = "not-allowed"; }, TypeError);
});

test("conflicts and exact pair allowlist", () => {
  const ledger = new OutcomeLedger(), decision = issue(ledger), event = feedback(decision);
  ledger.record(scope, event);
  reject(409, "event_conflict", () => ledger.record(scope, {...event, latency_ms: 73}));
  reject(409, "attempt_conflict", () => ledger.record(scope, {...event, event_id: "new-event"}));
  reject(409, "request_conflict", () => ledger.record(scope, {...event, request_id: "another"}));
  reject(409, "unauthorized_pair", () => ledger.record(scope, {
    ...event, actual: {model_id:"model-a", backend_id:"backend-b"}, event_id:"fresh", attempt_id:"fresh",
  }));
  const other = issue(ledger, scope, "gw-002");
  reject(409, "event_conflict", () => ledger.record(scope, feedback(other)));
  const separate = issue(ledger, "tenant-b");
  assert.equal(ledger.record("tenant-b", feedback(separate)).should_forward, true);
});

test("unknown expired wrong-scope and restart", () => {
  let now = 10;
  const ledger = new OutcomeLedger({ttl_s:5, clock:()=>now}), decision = issue(ledger), event = feedback(decision);
  reject(404, "decision_not_found", () => ledger.record("tenant-b", event));
  reject(404, "decision_not_found", () => ledger.record(scope, {...event, decision_id:"unknown"}));
  assert.equal([...ledger.entries.values()].some((e) => e.scopeTag.includes(scope)), false);
  assert.equal(ledger.record(scope, event).should_forward, true);
  now = 14.999;
  assert.equal(ledger.record(scope, event).replayed, true);
  now = 15;
  reject(404, "decision_not_found", () => ledger.record(scope, event));
  assert.equal(ledger.entries.size, 0);
  assert.equal(ledger.eventIndex.size, 0);
  reject(404, "decision_not_found", () => new OutcomeLedger().record(scope, event));
});

test("capacity refuses live eviction and limits attempts", () => {
  let now = 0;
  const ledger = new OutcomeLedger({ttl_s:2, max_decisions:1, max_attempts:1, clock:()=>now});
  const decision = issue(ledger), event = feedback(decision);
  ledger.record(scope, event);
  reject(503, "ledger_capacity", () => issue(ledger, scope, "gw-002"));
  reject(409, "attempt_capacity", () => ledger.record(scope, {...event, event_id:"other", attempt_id:"other"}));
  assert.equal(ledger.record(scope, event).replayed, true);
  now = 3;
  const replacement = issue(ledger);
  assert.notEqual(replacement.decision_id, decision.decision_id);
  assert.equal(ledger.record(scope, feedback(replacement)).should_forward, true);
});

test("plan requires exact primary and bounded pair count", () => {
  const ledger = new OutcomeLedger({max_pairs:1});
  reject(400, "invalid_plan", () => issue(ledger));
  const pair = {model_id:"model-a", backend_id:"backend-a"};
  reject(400, "invalid_plan", () => ledger.issue(scope, {
    request_id:"r", planned:pair, authorized_pairs:[{model_id:"model-b",backend_id:"backend-b"}],
  }));
  const got = ledger.issue(scope, {request_id:"r", planned:pair, authorized_pairs:[pair]});
  assert.equal(got.authorized_pairs.length, 1);
  assert.deepEqual(got.planned, pair);
});

for (const override of fixture.invalid_usage_overrides) {
  test(`invalid usage does not poison event: ${JSON.stringify(override)}`, () => {
    const ledger = new OutcomeLedger(), decision = issue(ledger), event = feedback(decision);
    reject(400, "invalid_feedback", () => ledger.record(scope, {...event, usage:{...event.usage,...override}}));
    assert.equal(ledger.record(scope, event).should_forward, true);
  });
}

for (const override of [
  {event_id:"not opaque\n"}, {attempt_id:"x".repeat(129)}, {outcome:"partial"},
  {latency_ms:NaN}, {latency_ms:Infinity}, {latency_ms:-1},
  {actual:{model_id:"model-a",backend_id:"backend-a",key:"secret"}},
  {usage:{input_tokens:1}}, {usage:null}, {prompt:"secret"}, {provider_error:"secret"},
  {actual:{model_id:"m",backend_id:"\ud800"}},
]) {
  test(`reject malformed or sensitive extra fields ${Object.keys(override).join(",")}`, () => {
    const ledger = new OutcomeLedger(), decision = issue(ledger);
    reject(400, "invalid_feedback", () => ledger.record(scope, feedback(decision, override)));
  });
}

test("cancelled terminal attempts can omit usage and latency", () => {
  const ledger = new OutcomeLedger(), decision = issue(ledger), event = feedback(decision, {outcome:"cancelled"});
  delete event.usage;
  delete event.latency_ms;
  const receipt = ledger.record(scope, event);
  assert.deepEqual(receipt.event, event);
  assert.equal(ledger.record(scope, event).replayed, true);
});


test("two successful hedged attempts have no authoritative winner", () => {
  const ledger = new OutcomeLedger(), decision = issue(ledger);
  const first = ledger.record(scope, feedback(decision, {
    event_id:"primary-event", attempt_id:"primary-attempt",
    actual:decision.planned, outcome:"succeeded",
  }));
  const second = ledger.record(scope, feedback(decision, {
    event_id:"hedge-event", attempt_id:"hedge-attempt", outcome:"succeeded",
  }));
  assert(first.should_forward && second.should_forward);
  assert.notDeepEqual(first.event.actual, second.event.actual);
  assert.equal(first.event.outcome, "succeeded");
  assert.equal(second.event.outcome, "succeeded");
  assert.deepEqual(first.decision, decision);
  assert.deepEqual(second.decision, decision);
  for (const receipt of [first, second]) {
    assert.equal(Object.hasOwn(receipt.event, "served"), false);
    assert.equal(Object.hasOwn(receipt.event, "winner"), false);
    assert.equal(ledger.record(scope, receipt.event).replayed, true);
  }
});
