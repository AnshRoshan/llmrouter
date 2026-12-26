import test from "node:test";
import assert from "node:assert/strict";
import {
  BackendRegistry, BackendSpec, CacheSemantics, PolicyEngine, PriceCard, PriceRegistry,
  RoutingRequest, SessionPolicy, SessionStore, WorkloadClass, WorkloadSource,
  takeSnapshot, restoreSnapshot,
} from "../dist/index.js";

function request(allowed = [], turns = 9) {
  return RoutingRequest.fromPayload({
    messages: [{role: "system", content: "s".repeat(8000)}, {role: "user", content: "hi"}],
    workload: "chat", session_id: "s", expected_gap_s: 5, expected_turns: turns,
    constraints: {allowed_models: allowed},
  });
}
function makeEngine() {
  const cache = new CacheSemantics(.1, 1.25, 2, 1024);
  const card = (id, price, quality) => new PriceCard(id, price, 1, cache,
    200000, true, false, undefined, undefined, {chat: quality});
  const prices = new PriceRegistry(new Map([
    ["current", card("current", 3, .1)],
    ["target", card("target", 1, .99)],
  ]));
  return new PolicyEngine(prices, new BackendRegistry([
    new BackendSpec("current-api", {models: ["current"]}),
    new BackendSpec("target-api", {models: ["target"]}),
  ]));
}

test("store touch activity is distinct from a recorded turn", () => {
  const store = new SessionStore(10, 2);
  const s = new SessionPolicy("s", WorkloadClass.Chat, WorkloadSource.ExplicitTag,
    1, "current", "current-api", 100);
  store.put(s, 100);
  assert.equal(store.peek("s"), s);
  assert.equal(s.lastSeen, 100);
  assert.equal(store.get("s", 102), s);
  assert.equal(s.lastSeen, 102);
  assert.equal(store.touch("s", 103), s);
  assert.equal(s.lastSeen, 103);
  assert.equal(s.turnsSeen, 0);
  assert.equal(s.expiresAt, 110);
  s.recordTurn();
  s.recordUsage(30, 10);
  assert.equal(s.turnsSeen, 1);
  assert.equal(store.touch("s", 111), null);
});

for (const [recorded, expected] of [[3, "target"], [4, "current"]]) {
  test(`inclusive migration horizon ignores extra previews: ${recorded}`, () => {
    const e = makeEngine(), req = request(["current"]);
    for (let i = 0; i < recorded; i++) {
      const d = e.decide(req);
      for (let n = 0; n < 4; n++) assert.equal(e.decide(req).modelId, "current");
      e.recordDecision(req, d);
      assert.equal(e.sessions.peek(req.stickyKey()).turnsSeen, i + 1);
    }
    const s = e.sessions.peek(req.stickyKey()), d = e.decide(request());
    assert.equal(d.candidates[0].modelId, "target");
    assert.equal(d.modelId, expected);
    assert.equal(s.turnsSeen, recorded);
    assert.equal(s.turnsSeenSemantics, "recorded");
  });
}

test("feedback and stateless prediction do not count or touch turns", () => {
  const e = makeEngine(), req = request(["current"]), d = e.decide(req);
  assert.equal(e.sessions.peek(req.stickyKey()), null);
  const s = e.recordDecision(req, d);
  assert.equal(s.turnsSeen, 1);
  // Same feedback operation used by the v1 sidecar, separate from recordDecision.
  s.recordUsage(900, 100);
  e.sessions.put(s);
  assert.equal(s.turnsSeen, 1);
  assert.ok(Math.abs(s.observedCacheHitRate - .9) < 1e-12);
  s.lastSeen -= 10;
  const fields = () => [s.turnsSeen, s.lastSeen, s.expiresAt, s.invalidatorsHash,
    s.pinnedModel, s.pinnedBackend, s.switchedAt, s.strandedCount];
  const before = fields();
  e.decide(request(), undefined, null, false);
  assert.deepEqual(fields(), before);
});

for (const legacy of [false, true]) {
  test(`v1 snapshot preserves count provenance across restart; legacy=${legacy}`, () => {
    const req = request(["current"]), e = makeEngine();
    for (let n = 0; n < 3; n++) e.recordDecision(req, e.decide(req));
    const snap = JSON.parse(JSON.stringify(takeSnapshot(e)));
    const entry = snap.sessions[req.stickyKey()];
    let marker = "recorded";
    if (legacy) {
      delete entry.turns_seen_semantics;
      entry.turns_seen = 4;
      marker = "legacy_lookup_baseline";
    }
    const e2 = makeEngine();
    restoreSnapshot(e2, snap);
    const s = e2.sessions.peek(req.stickyKey()), oldCount = entry.turns_seen;
    assert.equal(s.turnsSeen, oldCount);
    assert.equal(s.turnsSeenSemantics, marker);
    const d = e2.decide(req);
    assert.equal(s.turnsSeen, oldCount);
    e2.recordDecision(req, d);
    assert.equal(s.turnsSeen, oldCount + 1);
    const next = takeSnapshot(e2), row = next.sessions[req.stickyKey()];
    assert.equal(row.turns_seen, oldCount + 1);
    assert.equal(row.turns_seen_semantics, marker);
    assert.equal(row.pinned_model, entry.pinned_model);
    const e3 = makeEngine();
    restoreSnapshot(e3, next);
    const again = e3.sessions.peek(req.stickyKey());
    assert.equal(again.turnsSeen, oldCount + 1);
    assert.equal(again.turnsSeenSemantics, marker);
  });
}
