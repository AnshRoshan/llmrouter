import test from "node:test";
import assert from "node:assert/strict";
import {
  BackendRegistry, BackendSpec, CacheSemantics, PolicyEngine,
  PriceCard, PriceRegistry, RoutingRequest, WorkloadClass, WorkloadResolver,
  WorkloadSource,
} from "../dist/index.js";

const PROFILE = "synthetic-long-session";

function engine(horizon, pacing = false) {
  const cache = new CacheSemantics(.1, 1.25, 2, 1024);
  const card = (id, price, quality) => new PriceCard(id, price, 1, cache,
    200000, true, false, undefined, undefined, {chat: quality});
  const prices = new PriceRegistry(new Map([
    ["current", card("current", pacing ? 300 : 3, pacing ? .99 : .1)],
    ["target", card("target", 1, pacing ? .7 : .99)],
  ]));
  return new PolicyEngine(prices, new BackendRegistry([
    new BackendSpec("current-api", {models: ["current"]}),
    new BackendSpec("target-api", {models: ["target"]}),
  ]), new WorkloadResolver({
    [PROFILE]: {name: PROFILE, workload: WorkloadClass.Chat, expectedTurns: horizon},
  }));
}

function request({allowed = [], turns = null, profile = PROFILE, budget = null} = {}) {
  return RoutingRequest.fromPayload({
    messages: [{role: "system", content: "s".repeat(8000)}, {role: "user", content: "hi"}],
    agent_profile: profile, session_id: "profile-session",
    expected_gap_s: 5, expected_turns: turns,
    constraints: {allowed_models: allowed, budget_remaining_usd: budget},
  });
}

function recordThree(e, profile = PROFILE) {
  const first = request({allowed: ["current"], profile});
  for (let n = 0; n < 3; n++) e.recordDecision(first, e.decide(first));
  return e.sessions.peek(first.stickyKey());
}

test("profile horizon governs guarded migration at the same recorded turn", () => {
  for (const [horizon, turns, expected] of [
    [9, null, "target"], [9, 8, "current"], [9, 0, "current"],
    [null, null, "current"], [0, null, "current"], [9.0, null, "target"],
  ]) {
    const e = engine(horizon), session = recordThree(e), d = e.decide(request({turns}));
    assert.equal(d.workloadSource, WorkloadSource.AgentProfile);
    assert.equal(d.candidates[0].modelId, "target");
    assert.deepEqual([d.modelId, d.backendId], [expected, expected + "-api"]);
    assert.equal(d.switched, expected === "target");
    assert.equal(session.turnsSeen, 3);
    assert.deepEqual(d.reasons.filter(x => x.includes("expected turns from agent profile")),
      horizon != null && turns == null ? [`expected turns from agent profile: ${horizon}`] : []);

  }
});

test("unselected or unknown profile does not contribute a horizon", () => {
  for (const profile of [null, "unknown"]) {
    const e = engine(9);
    recordThree(e, profile);
    const d = e.decide(request({profile}));
    assert.equal(d.modelId, "current");
    assert.ok(!d.reasons.some(x => x.includes("expected turns from agent profile")));
  }
});

test("invalid configured horizon preserves prior and explains fallback", () => {
  for (const bad of [false, true, -1, 1.5, NaN, Infinity, 2**53, "9"]) {
    const e = engine(bad);
    recordThree(e);
    const d = e.decide(request());
    assert.equal(d.modelId, "current");
    assert.ok(d.reasons.some(x => x.includes("invalid agent profile expected turns")));
    assert.equal(e.sessions.peek(request().stickyKey()).turnsSeen, 3);
    const explicit = e.decide(request({turns: 9}));
    assert.equal(explicit.modelId, "target");
    assert.ok(!explicit.reasons.some(x => x.includes("invalid agent profile expected turns")));
  }
});

test("profile total also drives budget pacing and explanation", () => {
  const short = engine(1, true).decide(request({budget: .6}));
  const long = engine(9, true).decide(request({budget: .6}));
  const explicit = engine(9, true).decide(request({turns: 1, budget: .6}));
  assert.deepEqual([short.modelId, long.modelId, explicit.modelId], ["current", "target", "current"]);
  assert.ok(long.reasons.some(x => x.includes("expected turns from agent profile: 9")));
  assert.ok(long.candidates.find(c => c.modelId === "current").reasons.some(x => x.includes("budget pacing")));
  assert.ok(!explicit.reasons.some(x => x.includes("expected turns from agent profile")));
  const modeled = long.toPayload();
  modeled.reasons = modeled.reasons.filter(x => !x.startsWith("expected turns from agent profile"));
  assert.deepEqual(modeled, engine(9, true).decide(request({turns: 9, budget: .6})).toPayload());
  assert.equal(long.candidates.find(c => c.modelId === "current").costUsd, .09209);
});
