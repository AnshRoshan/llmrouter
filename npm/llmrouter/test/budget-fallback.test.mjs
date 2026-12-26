import test from "node:test";
import assert from "node:assert/strict";
import {
  BackendRegistry, BackendSpec, PolicyEngine, PriceRegistry, RoutingRequest, buildEngine,
} from "../dist/index.js";

function request(constraints, longPrefix = false) {
  return RoutingRequest.fromPayload({
    messages: [{role: "system", content: "A ".repeat(longPrefix ? 6000 : 1)}, {role: "user", content: "hi"}],
    workload: "chat", session_id: "budget", expected_turns: 1, constraints,
  });
}

test("impossible per-turn cap beats warm model pin even with no migration payback", () => {
  const engine = buildEngine();
  const first = request({allowed_models: ["gpt-frontier-class"]}, true);
  engine.recordDecision(first, engine.decide(first));
  const second = request({max_cost_usd: .0001, allowed_models: ["gpt-frontier-class", "gpt-mini-class"]}, true);
  const d = engine.decide(second);
  const cheapest = [...d.candidates].sort((a,b) => a.costUsd-b.costUsd)[0];

  assert.ok(cheapest.costUsd > .0001);
  assert.deepEqual([d.modelId,d.backendId], [cheapest.modelId,cheapest.backendId]);
  assert.equal(d.modelId,"gpt-mini-class");
  assert.ok(d.switched && !d.stranded);
  assert.ok(d.reasons.some(r => r.includes(`cheapest (${d.modelId}@${d.backendId})`)));
  engine.recordDecision(second,d);
  assert.equal(engine.sessions.peek(first.stickyKey()).pinnedModel,cheapest.modelId);
});

for (const [factor,expected] of [[2,"base"],[1,"pinned"]]) {
  test(`impossible cap chooses the cheaper backend, preserving equal-price pin: ${factor}`, () => {
    const model = "gpt-mini-class";
    const e = new PolicyEngine(new PriceRegistry(),new BackendRegistry([
      new BackendSpec("base",{models:[model]}),
      new BackendSpec("pinned",{models:[model],costFactor:factor}),
    ]));
    const first = request({allowed_pairs:[{model_id:model,backend_id:"pinned"}]});
    e.recordDecision(first,e.decide(first));
    const second = request({max_cost_usd:0});
    const d = e.decide(second);

    assert.deepEqual([d.modelId,d.backendId], [model,expected]);
    assert.equal(d.candidates.length,2);
    assert.equal(d.switched,expected !== "pinned");
    e.recordDecision(second,d);
    const session = e.sessions.peek(second.stickyKey());
    assert.equal(session.pinnedBackend,expected);
    assert.equal(session.alreadySwitched,false);
  });
}
