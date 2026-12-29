import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  parseFleet, PolicyEngine, WorkloadResolver, RoutingRequest, identityConfig,
  takeSnapshot, restoreSnapshot, BackendRegistry, BackendSpec,
} from "../dist/index.js";
const fixture = JSON.parse(readFileSync(new URL("../../../llmrouter/tests/fixtures/health-snapshot-deadlines.json", import.meta.url), "utf8"));
const schemes = [identityConfig(), identityConfig("canonical-v2", "synthetic-health-test")];

function clock(mono, fn, wall = 1000000) {
  const original = Object.getOwnPropertyDescriptor(globalThis, "performance"), dateNow = Date.now;
  Object.defineProperty(globalThis, "performance", { value: { now: () => mono * 1000 }, configurable: true });
  Date.now = () => wall * 1000;
  try { return fn(); }
  finally {
    Object.defineProperty(globalThis, "performance", original);
    Date.now = dateNow;
  }
}

function engine(identity) {
  const { prices, backends } = parseFleet(fixture.fleet);
  return new PolicyEngine(prices, backends, new WorkloadResolver(), undefined, undefined, undefined, identity);
}
function request(identity, sid = "a") {
  return RoutingRequest.fromPayload({
    messages: [{ role: "user", content: "synthetic" }], session_id: "aff2:" + sid.repeat(64), workload: "chat",
    constraints: { allowed_pairs: ["a", "b"].map(backend_id => ({ model_id: "synthetic-model", backend_id })) },
  }, identity);
}
function decision(e, now) {
  const req = request(e.identity);
  return e.identity.namespace ? e.decideDetached(req, null, now) : e.decide(req, now, null, false);
}
function history(identity, c) {
  const source = engine(identity), h = source.backends.health("a");
  for (let i = 0; i < c.failures; i++) h.recordFailure("synthetic", c.retry, 1000);
  return source;
}

for (const identity of schemes) {
  for (const c of fixture.cases) test(`${identity.scheme}: signed deadlines ${c.id}`, () => {
    const source = history(identity, c), h = source.backends.health("a");
    const snap = clock(c.saved, () => {
      assert.equal(decision(source, c.saved).backendId, c.route);
      h.inFlight = 12; h.halfOpenProbes = 1;
      return takeSnapshot(source);
    });
    const row = snap.backend_health.a;
    assert.equal(row.open_until_age, c.open_age);
    assert.equal(row.rate_limited_until_age, c.rate_age);
    assert.equal(Object.hasOwn(row, "open_until_set"), c.marker);
    if (c.marker) assert.equal(row.open_until_set, true);
    const target = engine(identity);
    clock(c.restored, () => {
      restoreSnapshot(target, snap);
      const restored = target.backends.health("a");
      assert.equal(restored.openUntil, c.open);
      assert.equal(restored.rateLimitedUntil, c.rate);
      assert.equal(restored.inFlight, 0); assert.equal(restored.halfOpenProbes, 0);
      assert.equal(restored.isHalfOpen(c.restored), c.half_open);
      assert.equal(decision(target, c.restored).backendId, c.route);
      if (c.half_open) {
        restored.halfOpenProbes = 1;
        assert.equal(decision(target, c.restored).backendId, "b");
        restored.halfOpenProbes = 0;
        restored.recordSuccess(5, c.restored);
        assert(!restored.isHalfOpen(c.restored));
      }
      if (c.open_age < 0) {
        assert(restored.isHalfOpen(c.open));
        assert(!restored.isAvailable(c.open - .25));
      }
      if (c.rate_age < 0) {
        assert(!restored.isAvailable(c.rate - .25));
        assert(restored.isAvailable(c.rate));
      }
    }, 1007200); // wall downtime does not renew or subtract monotonic rebase duration
  });

  test(`${identity.scheme}: old ambiguous zero still closed`, () => {
    const row = fixture.cases.find(c => c.id === "exact-deadline");
    const snap = clock(row.saved, () => takeSnapshot(history(identity, row)));
    delete snap.backend_health.a.open_until_set;
    clock(0, () => {
      const target = engine(identity); restoreSnapshot(target, snap);
      const h = target.backends.health("a");
      assert.equal(h.openUntil, 0); assert(h.isAvailable(0)); assert(!h.isHalfOpen(0));
    });
  });

  function populated(sid, tick) {
    const e = engine(identity);
    return clock(tick, () => {
      const req = request(identity, sid);
      e.recordDecision(req, e.decide(req, tick), undefined, tick);
      e.backends.health("b").recordSuccess(5, tick);
      return e;
    });
  }

  const malformed = [...fixture.malformed_fields,
    {open_until_age: NaN}, {rate_limited_until_age: -Infinity},
    {rate_limited_until_age: -Number.MIN_VALUE},
    {open_until_set: true, open_until_age: 0, rate_limited_until_age: 0},
  ];
  for (const [i, bad] of malformed.entries()) test(`${identity.scheme}: malformed deadline ${i} is atomic`, () => {
    const source = populated("a", 1000), target = populated("b", 20);
    const snap = clock(1000, () => takeSnapshot(source));
    Object.assign(snap.backend_health.b, bad);
    const before = clock(20, () => takeSnapshot(target));
    const dueMarker = bad.open_until_set === true && bad.open_until_age === 0;
    clock(dueMarker ? 0 : 20, () => assert.throws(() => restoreSnapshot(target, snap), /deadline|due circuit/));
    assert.deepEqual(clock(20, () => takeSnapshot(target)), before);
  });

  test(`${identity.scheme}: elapsed circuit at zero and overflow refuse`, () => {
    const row = fixture.cases.find(c => c.id === "half-open-younger-clock");
    const snap = clock(row.saved, () => takeSnapshot(history(identity, row)));
    const target = populated("b", 20), before = clock(20, () => takeSnapshot(target));
    clock(0, () => assert.throws(() => restoreSnapshot(target, snap), /due circuit/));
    snap.backend_health.a.open_until_age = -Number.MAX_VALUE;
    clock(1e305, () => assert.throws(() => restoreSnapshot(target, snap), /unrepresentable health deadline/));
    clock(NaN, () => assert.throws(() => restoreSnapshot(target, snap), /invalid health restore clock/));
    assert.deepEqual(clock(20, () => takeSnapshot(target)), before);
  });

  test(`${identity.scheme}: missing and null age remain old zero defaults`, () => {
    const snap = clock(10, () => takeSnapshot(engine(identity)));
    delete snap.backend_health.a.open_until_age;
    snap.backend_health.a.rate_limited_until_age = null;
    clock(0, () => {
      const target = engine(identity); restoreSnapshot(target, snap);
      const h = target.backends.health("a");
      assert.equal(h.openUntil, 0); assert.equal(h.rateLimitedUntil, 0);
    });
  });
}

// A direct SDK BackendSpec supports these symbolic IDs even though strict
// fleet-file IDs have a narrower grammar. A reserved JS property name must
// be an own serialized health row, never an object prototype setter.
const programmaticCases = fixture.cases.filter(c =>
  ["closed-zero", "open", "rate-limited", "both-active", "exact-deadline"].includes(c.id));
for (const identity of schemes) for (const backendId of ["a", "__proto__", "constructor"]) {
  for (const c of programmaticCases) test(`${identity.scheme}: programmatic ${backendId} ${c.id} health snapshot`, () => {
    function makeEngine() {
      const { prices } = parseFleet(fixture.fleet);
      return new PolicyEngine(prices, new BackendRegistry([
        new BackendSpec(backendId, {models: ["synthetic-model"], priority: 0, costFactor: 1}),
        new BackendSpec("b", {models: ["synthetic-model"], priority: 1, costFactor: 10}),
      ]), new WorkloadResolver(), undefined, undefined, undefined, identity);
    }
    const req = RoutingRequest.fromPayload({messages: [{role: "user", content: "synthetic"}], workload: "chat",
      session_id: "aff2:" + "a".repeat(64),
      constraints: {allowed_pairs: [backendId, "b"].map(backend_id => ({model_id: "synthetic-model", backend_id}))}}, identity);
    const selected = (e, now) => (identity.namespace ? e.decideDetached(req, null, now)
      : e.decide(req, now, null, false)).backendId;
    const expected = c.route === "a" ? backendId : "b";
    const source = makeEngine(), health = source.backends.health(backendId);
    for (let j = 0; j < c.failures; j++) health.recordFailure("synthetic", c.retry, 1000);
    const snap = clock(c.saved, () => {
      assert.equal(selected(source, c.saved), expected);
      health.inFlight = 12; health.halfOpenProbes = 1;
      return takeSnapshot(source);
    });
    assert.equal(Object.getPrototypeOf(snap.backend_health), Object.prototype);
    assert.deepEqual(Object.keys(snap.backend_health), [backendId, "b"]);
    const desc = Object.getOwnPropertyDescriptor(snap.backend_health, backendId);
    assert(desc && desc.enumerable && desc.writable && desc.configurable && Object.hasOwn(desc, "value"));
    assert.deepEqual([desc.value.failures, desc.value.open_until_age, desc.value.rate_limited_until_age],
      [c.failures, c.open_age, c.rate_age]);
    assert.equal(Object.hasOwn(desc.value, "open_until_set"), c.marker);
    for (const transfer of [snap, JSON.parse(JSON.stringify(snap))]) {
      const target = makeEngine();
      clock(c.restored, () => {
        restoreSnapshot(target, transfer);
        const h = target.backends.health(backendId);
        assert.deepEqual([h.failures, h.openUntil, h.rateLimitedUntil], [c.failures, c.open, c.rate]);
        assert.deepEqual([h.inFlight, h.halfOpenProbes], [0, 0]);
        assert.equal(h.isHalfOpen(c.restored), c.half_open);
        assert.equal(selected(target, c.restored), expected);
        if (c.half_open) {
          h.halfOpenProbes = 1;
          assert.equal(selected(target, c.restored), "b");
        }
      });
    }
  });
}

function outageSnapshot(identity, failures) {
  // Generate actual failures only when their circuit permits a new probe.
  const source = engine(identity), h = source.backends.health("a");
  let tick = 1000;
  for (let i = 0; i < failures; i++) {
    assert(h.isAvailable(tick));
    h.recordFailure("synthetic outage", null, tick);
    tick = Math.max(tick + 1, h.openUntil);
  }
  return clock(tick, () => JSON.parse(JSON.stringify(takeSnapshot(source))));
}

for (const identity of schemes) {
  for (const c of fixture.backoff_cases) test(
    `${identity.scheme}: capped backoff after ${c.restored_failures ?? c.failures} failures`, () => {
      const snapshot = outageSnapshot(identity, c.failures);
      const failures = c.restored_failures ?? c.failures, backoff = c.next_backoff;
      if (Object.hasOwn(c, "restored_failures")) {
        // Synthetic valid persisted counters, not a million actual probes.
        Object.assign(snapshot.backend_health.a, {
          failures, consecutive_failures: failures,
        });
      }
      let target = engine(identity);
      const active = clock(20, () => {
        restoreSnapshot(target, snapshot);
        const h = target.backends.health("a");
        assert.equal(h.consecutiveFailures, failures);
        assert(h.isAvailable(20));
        assert.equal(decision(target, 20).backendId, "a");
        h.recordFailure("failed recovery", null, 20);
        assert.equal(h.failures, failures + 1);
        assert.equal(h.consecutiveFailures, failures + 1);
        assert.equal(h.lastError, "failed recovery");
        assert.equal(h.openUntil, 20 + backoff);
        assert(!h.isAvailable(20));
        assert.equal(decision(target, 20).backendId, "b");
        return takeSnapshot(target);
      });
      assert.equal(active.backend_health.a.open_until_age, -backoff);

      // A further restart during the gate preserves the cap and recovery phase.
      target = engine(identity);
      clock(50, () => {
        restoreSnapshot(target, active);
        const h = target.backends.health("a"), due = 50 + backoff;
        assert.equal(h.openUntil, due);
        assert.equal(decision(target, due - .25).backendId, "b");
        assert(h.isHalfOpen(due));
        assert.equal(decision(target, due).backendId, "a");
        h.recordFailure("failed again", 90, due);
        assert.equal(h.failures, failures + 2);
        assert.equal(h.consecutiveFailures, failures + 2);
        assert.equal(h.openUntil, due + Math.min(backoff * 2, 60));
        assert.equal(h.rateLimitedUntil, due + 90);
        assert.equal(decision(target, due + 89.75).backendId, "b");
        assert.equal(decision(target, due + 90).backendId, "a");
        h.recordSuccess(5, due + 90);
        assert.equal(h.consecutiveFailures, 0);
        assert.equal(h.openUntil, 0);
        assert.equal(h.failures, failures + 2);
        assert.equal(h.successes, 1);
        assert(!h.isHalfOpen(due + 90));
      });
    });
}
