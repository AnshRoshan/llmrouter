import test from "node:test";
import assert from "node:assert/strict";
import { BackendRegistry, BackendSpec, PolicyEngine, PriceRegistry,
  RoutingRequest, WorkloadResolver, Message, WorkloadClass } from "../dist/index.js";

const MODEL = "gpt-mini-class", OTHER = "claude-haiku-class";
function engine() {
  const prices = new PriceRegistry();
  const backends = new BackendRegistry([
    new BackendSpec("a", { models: [MODEL], costFactor: .1 }),
    new BackendSpec("b", { models: [MODEL] }),
    new BackendSpec("c", { models: [OTHER] }),
  ]);
  return new PolicyEngine(prices, backends, new WorkloadResolver());
}
const pair = (model_id, backend_id) => ({ model_id, backend_id });
function request(allowedPairs, allowedModels = [], session_id = "s") {
  const constraints = { allowed_models: allowedModels };
  if (allowedPairs !== undefined) constraints.allowed_pairs = allowedPairs;
  return RoutingRequest.fromPayload({
    workload: "chat", messages: [{ role: "user", content: "synthetic example ".repeat(500) }],
    session_id, constraints,
  });
}

test("exact-pair wire shape: omitted is legacy, explicit empty means no route", () => {
  const e = engine();
  assert.ok(e.decide(request(undefined)).candidates.length > 0);
  assert.throws(() => e.decide(request([])), /explicitly empty/);
  for (const bad of [null, "bad", [{}], [pair(MODEL, 1)],
    [{...pair(MODEL, "b"), surprise: true}]]) {
    assert.throws(() => request(bad), /allowed_pairs/);
  }
  for (const bad of [pair(MODEL, "missing"), pair(OTHER, "a"), pair("missing", "a")]) {
    assert.throws(() => e.decide(request([pair(MODEL, "a"), bad])),
      /unknown model\/backend pair/);
  }
});

test("same model revoked backend cannot reappear in sticky policy or feedback", () => {
  const e = engine();
  const first = request([pair(MODEL, "a")]);
  const d = e.decide(first);
  assert.deepEqual(d.candidates.map(c => [c.modelId, c.backendId]), [[MODEL, "a"]]);
  e.recordDecision(first, d, {cacheReadTokens: 90, cacheWriteTokens: 10});
  assert.ok(Math.abs(e.sessions.peek("sid:s").observedCacheHitRate - .9) < 1e-12);

  const second = request([pair(MODEL, "b")]);
  const d2 = e.decide(second);
  assert.deepEqual([d2.modelId, d2.backendId], [MODEL, "b"]);
  assert.deepEqual(d2.candidates.map(c => [c.modelId, c.backendId]), [[MODEL, "b"]]);
  assert.equal(d2.reusedSession, true);
  e.recordDecision(second, d2);
  const session = e.sessions.peek("sid:s");
  assert.equal(session.pinnedBackend, "b");
  assert.equal(session.observedCacheHitRate, null);
  assert.deepEqual(session.ewma, [0, 0]);
  assert.equal(e.decide(request([pair(MODEL, "a"), pair(MODEL, "b")])).backendId, "b");
});

test("revocation overrides model no-oscillation lock and intersects model restriction", () => {
  const e = engine();
  const first = request([pair(MODEL, "a")]);
  e.recordDecision(first, e.decide(first));
  e.sessions.peek("sid:s").switchedAt = 1;
  const d = e.decide(request([pair(OTHER, "c")]));
  assert.deepEqual([d.modelId, d.backendId, d.switched], [OTHER, "c", true]);
  assert.throws(() => e.decide(request([pair(OTHER, "c")], [MODEL])), /filtered out/);
});

test("strict pair constructor validates in-process shape too", () => {
  assert.throws(() => new RoutingRequest([new Message("user", "hi")], WorkloadClass.Chat,
    null, null, [], [], new Set(), {allowedPairs: null}), /allowed_pairs/);
});
