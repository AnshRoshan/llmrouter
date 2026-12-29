import assert from "node:assert/strict";
import test from "node:test";
import { buildEngine, createDecideServer, identityConfig, RoutingRequest } from "../dist/index.js";

const payload = {
  messages: [{ role: "system", content: "s".repeat(8000) }, { role: "user", content: "synthetic" }],
  workload: "chat", session_id: "synthetic-expiry", constraints: { allowed_models: ["gpt-mini-class"] },
};
const feedback = { input_tokens: 100, output_tokens: 5, cache_read_tokens: 900, cache_write_tokens: 100 };
const schemes = [identityConfig(), identityConfig("canonical-v2", "synthetic-expiry-test")];

for (const identity of schemes) {
  for (const [name, now, zero, live, missing] of [
    ["before", 4599.75, false, true, false],
    ["exact-legacy-deadline", 4600, false, true, false],
    ["expired", 4600.25, false, false, false],
    ["old-zero-sentinel", 8000, true, true, false],
    ["missing", 1000, false, false, true],
    ["invalid-feedback-clock", 4599.75, false, false, false],
  ]) test(`${identity.scheme}: feedback ${name}`, async () => {
    const originalNow = Object.getOwnPropertyDescriptor(globalThis.performance, "now");
    let mono = 1000, invalidSample = false, sampledInvalid = false, sidecar;
    Object.defineProperty(globalThis.performance, "now", {
      value: () => {
        if (invalidSample) {
          invalidSample = false;
          sampledInvalid = true;
          return NaN;
        }
        return mono * 1000;
      }, configurable: true,
    });
    try {
      const engine = buildEngine(null, undefined, null, identity);
      const req = RoutingRequest.fromPayload(payload, identity);
      if (!missing) {
        for (let i = 0; i < 2; i++) {
          engine.recordDecision(req, engine.decide(req, mono), {cacheReadTokens:20,cacheWriteTokens:80}, mono);
        }
      }
      const old = engine.sessions.peek(req.stickyKey());
      if (zero) old.expiresAt = 0;
      const fields = s => [s.turnsSeen, s.expiresAt, s.lastSeen, s.observedCacheHitRate, ...s.ewma];
      const before = old ? fields(old) : null;
      mono = now;
      if (name === "invalid-feedback-clock") {
        // The first feedback lookup injects just one invalid acceptance-clock
        // reading; the subsequent legacy decision still sees a valid clock.
        // This is a feedback-only guard, not a general broken-clock contract.
        const peek = engine.sessions.peek.bind(engine.sessions);
        engine.sessions.peek = key => {
          engine.sessions.peek = peek;
          const prior = peek(key);
          invalidSample = true;
          return prior;
        };
      }
      sidecar = createDecideServer({ engine, token:"synthetic-only" });
      await new Promise(resolve => sidecar.server.listen(0, "127.0.0.1", resolve));
      const base = "http://127.0.0.1:" + sidecar.server.address().port;
      const headers = {"content-type":"application/json", authorization:"Bearer synthetic-only"};
      const response = await fetch(base + "/decide", {
        method:"POST", headers, body:JSON.stringify({...payload, observed_usage:feedback}),
      });
      assert.equal(response.status, 200);
      const d = await response.json();
      const reused = live || name === "invalid-feedback-clock";
      assert.equal(d.reused_session, reused);
      if (name === "invalid-feedback-clock") assert(sampledInvalid);
      const stats = await fetch(base + "/stats", {headers}).then(r => r.json());
      assert.equal(stats.cost_estimate.usage_rows, 1);
      assert.equal(stats.cost_estimate.priced_rows, Number(live));
      assert.equal(stats.cost_estimate.unpriced_rows, Number(!live));
      const current = engine.sessions.peek(req.stickyKey());
      if (reused) {
        assert.equal(current, old);
        assert.equal(current.turnsSeen, 3);
        assert.equal(current.expiresAt, now + 3600);
        if (live) assert(current.ewma[1] > before[5]);
        else {
          // A valid following decision can still reuse a live pin, but the
          // invalid feedback clock must leave its prior EWMA untouched.
          assert.deepEqual(current.ewma, before.slice(4));
          assert.equal(current.observedCacheHitRate, before[3]);
          assert.equal(stats.cost_estimate.subtotal_usd, null);
        }
      } else {
        assert.notEqual(current, old);
        assert.equal(current.turnsSeen, 1);
        assert.deepEqual(current.ewma, [0, 0]);
        assert.equal(current.observedCacheHitRate, null);
        if (old) assert.deepEqual(fields(old), before);
        assert.equal(stats.cost_estimate.subtotal_usd, null);
      }
    } finally {
      if (sidecar?.server.listening) await new Promise(resolve => sidecar.server.close(resolve));
      if (originalNow) Object.defineProperty(globalThis.performance, "now", originalNow);
      else delete globalThis.performance.now;
    }
  });
}
