import test from "node:test";
import assert from "node:assert/strict";
import {
  BackendRegistry, BackendSpec, CacheSemantics, PolicyEngine, PriceCard, PriceRegistry,
  RoutingRequest, SessionPolicy, WorkloadClass, WorkloadSource, affinityPrior,
} from "../dist/index.js";

function engine() {
  const cards = new Map(["high-min", "low-min"].map((key, i) =>
    [key, new PriceCard(key, 4, 12, new CacheSemantics(.1, 1.25, 2, i === 0 ? 4096 : 64),
      200000, true, false, undefined, undefined, {chat: .8})]));
  return new PolicyEngine(new PriceRegistry(cards), new BackendRegistry(
    [...cards.keys()].map(key => new BackendSpec(key + "-backend", {models: [key]}))));
}
function req(messages, allowed) {
  return RoutingRequest.fromPayload({
    messages: messages.map(([role, content]) => ({role, content})), workload: "chat",
    session_id: "test", expected_gap_s: 60, constraints: {allowed_models: allowed ?? []},
  });
}
function close(a, b) { assert.ok(Math.abs(a - b) < 1e-10, a + " != " + b); }

test("full first user input changes estimated cost", () => {
  const e = engine();
  const short = req([["user", "x".repeat(40)]], ["high-min"]);
  const long = req([["user", "x".repeat(40000)]], ["high-min"]);
  assert.equal(e.estimatePrefixTokens(long), 0);
  assert.equal(e.estimateTotalTokens(short), 10);
  assert.equal(e.estimateTotalTokens(long), 10000);
  close(e.decide(short).candidates[0].costUsd, .00604);
  close(e.decide(long).candidates[0].costUsd, .046);
});

test("text estimate does not count image block repr or UTF-16 units", () => {
  const e = engine();
  const r = req([["user", [{type: "image"}, {type: "text", text: "describe"}]]]);
  assert.equal(e.estimateTotalTokens(r), 2);
  assert.equal(e.estimateTotalTokens(req([["user", "😀".repeat(8)]])), 2);
});

test("new user and parallel tool outputs excluded from reusable prefix", () => {
  const e = engine();
  const r = req([["system", "s".repeat(4000)], ["user", "u".repeat(400)],
    ["assistant", "a".repeat(400)], ["user", "x".repeat(4000)]], ["low-min"]);
  assert.equal(e.estimatePrefixTokens(r), 1200);
  assert.equal(e.estimateTotalTokens(r), 2200);
  const cached = Math.trunc(1200 * affinityPrior(WorkloadClass.Chat, 60));
  const card = e.prices.require("low-min");
  close(e.decide(r).candidates[0].costUsd,
    card.cacheReadCost(cached) + card.inputCost(2200 - cached) + card.outputCost(500));
  const tool = req([["system", "s".repeat(4000)], ["user", "u".repeat(400)],
    ["assistant", "a".repeat(400)], ["tool", "x".repeat(400)], ["tool", "y".repeat(400)]]);
  assert.equal(e.estimatePrefixTokens(tool), 1200);
  assert.equal(e.estimateTotalTokens(tool), 1400);
});

test("each candidate honors its own cache threshold", () => {
  const e = engine();
  const r = req([["system", "s".repeat(4000)], ["user", "u".repeat(400)]]);
  const choices = new Map(e.decide(r).candidates.map(c => [c.modelId, c]));
  close(choices.get("high-min").costUsd, .0104);
  assert.ok(choices.get("high-min").reasons.includes("hit_rate=0.00"));
  const cached = Math.trunc(1000 * affinityPrior(WorkloadClass.Chat, 60));
  const card = e.prices.require("low-min");
  close(choices.get("low-min").costUsd,
    card.cacheReadCost(cached) + card.inputCost(1100 - cached) + card.outputCost(500));
  assert.ok(choices.get("low-min").costUsd < choices.get("high-min").costUsd);
  // Backward-compatible positional estimate helper.
  close(e.estimateTurnCost(e.prices.require("high-min"), 1000, .8), .0100);
  close(e.estimateTurnCost(card, 1000, .8), .00712);
});

test("learned cache hit rate cannot bypass a model minimum", () => {
  const e = engine();
  const r = req([["system", "s".repeat(4000)], ["user", "x".repeat(400)]], ["high-min"]);
  const session = new SessionPolicy(r.stickyKey(), WorkloadClass.Chat,
    WorkloadSource.ExplicitTag, 1, "high-min", "high-min-backend", 0);
  for (let i = 0; i < 5; i++) session.recordUsage(900, 100);
  e.sessions.put(session, 0);
  assert.ok(session.hitRate(0) > .8);
  const result = e.decide(r, 1).candidates[0];
  close(result.costUsd, .0104);
  assert.equal(result.affinity, 0);
  assert.ok(result.reasons.includes("hit_rate=0.00"));
});
