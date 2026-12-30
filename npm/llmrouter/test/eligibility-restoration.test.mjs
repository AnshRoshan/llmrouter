/** Exact host grant restoration timing, matching the Python synthetic controls.
 * The labels for a rejected/served attempt belong to an invented schedule;
 * these are actual decision-engine picks, not execution or delivery evidence.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  BackendRegistry, BackendSpec, CacheSemantics, PriceCard, PriceRegistry,
  PolicyEngine, RoutingRequest, loadFleet,
} from "../dist/index.js";

function fixture(sameModel) {
  if (sameModel) {
    const { prices, backends } = loadFleet(fileURLToPath(
      new URL("../../../integrations/litellm/tests/fixtures/local-fleet.json", import.meta.url),
    ));
    return {
      engine: new PolicyEngine(prices, backends),
      a: ["fixture-chat", "local-primary"],
      b: ["fixture-chat", "local-alternate"],
      history: [{ role: "system", content: "synthetic stable system prefix ".repeat(400) }],
    };
  }
  const a = ["fixture-model-a", "fixture-backend-a"];
  const b = ["fixture-model-b", "fixture-backend-b"];
  const cards = new Map([[a[0], 0], [b[0], 4]].map(([model, rate]) => [
    model, new PriceCard(
      model, rate, rate, new CacheSemantics(), undefined, undefined,
      undefined, undefined, undefined, { chat: .8 }, 100,
    ),
  ]));
  return {
    engine: new PolicyEngine(new PriceRegistry(cards), new BackendRegistry(
      [a, b].map(([model, backend]) => new BackendSpec(backend, { models: [model] })),
    )),
    a, b, history: [],
  };
}

function quotaEpisode({ sameModel, restoreOn, recordPredictions, forceA = false }) {
  const { engine, a, b, history } = fixture(sameModel);
  const both = [a, b], onlyB = [b];
  const label = pair => JSON.stringify(pair) === JSON.stringify(a) ? "A" : "B";
  const simulatedSuccessfulPicks = [], attempts = [];
  let records = 0;

  function makeRequest(allowed) {
    return RoutingRequest.fromPayload({
      messages: history,
      workload: "chat",
      session_id: "fixture-quota-session",
      expected_turns: 8,
      expected_gap_s: 5,
      constraints: {
        allowed_pairs: allowed.map(([model_id, backend_id]) => ({ model_id, backend_id })),
      },
    });
  }

  function select(turn, allowed, rejected = false) {
    const req = makeRequest(allowed);
    const now = 100 + attempts.length;
    const decision = engine.decide(req, now, new Date(Date.UTC(2026, 0, 1, 0, turn)));
    const pair = [decision.modelId, decision.backendId];
    assert.deepEqual(
      decision.candidates.map(c => JSON.stringify([c.modelId, c.backendId])).sort(),
      allowed.map(p => JSON.stringify(p)).sort(),
    );
    assert.ok(allowed.some(p => JSON.stringify(p) === JSON.stringify(pair)));
    if (rejected) assert.deepEqual(pair, a);
    if (recordPredictions) {
      const session = engine.recordDecision(req, decision, undefined, now);
      assert.equal(session.turnsSeen, ++records);
      assert.deepEqual([session.pinnedModel, session.pinnedBackend], pair);
    } else {
      assert.equal(engine.sessions.peek(req.stickyKey()), null);
    }
    attempts.push({ turn, name: label(pair), rejected });
    if (!rejected) {
      simulatedSuccessfulPicks.push(label(pair));
      history.push({ role: "assistant", content: "fixture reply " + label(pair) });
    }
    return decision;
  }

  for (let turn = 1; turn <= 6; turn++) {
    history.push({ role: "user", content: "synthetic quota turn " + turn });
    if (turn === 3) {
      // v1 records recommendations, including the synthetic rejection,
      // followed by a separately authorized B-only retry.
      assert.equal(select(turn, both, true).switched, false);
      assert.equal(select(turn, onlyB).switched, recordPredictions && !sameModel);
      const denied = makeRequest([]);
      const previous = engine.sessions.peek(denied.stickyKey());
      const snapshot = JSON.stringify(previous);
      const previousCount = engine.decisionCount;
      assert.throws(() => engine.decide(denied, 100 + attempts.length), /allowed_pairs explicitly empty/);
      assert.equal(engine.sessions.peek(denied.stickyKey()), previous);
      assert.equal(JSON.stringify(previous), snapshot);
      assert.equal(engine.decisionCount, previousCount);
    } else {
      // Null restoreOn means the host deliberately never restores A.
      let eligible = turn >= 4 && (restoreOn === null || turn < restoreOn) ? onlyB : both;
      if (forceA && turn === restoreOn) eligible = [a];
      const d = select(turn, eligible);
      if (forceA && turn === restoreOn) {
        assert.equal(d.switched, recordPredictions && !sameModel);
      }
      if (recordPredictions && !sameModel && !forceA && restoreOn !== null && turn >= restoreOn) {
        assert.ok(d.reasons.some(reason => reason.includes("no-oscillation lock")));
      }
    }
  }

  assert.equal(attempts.length, 7);
  assert.deepEqual(attempts.filter(a => a.rejected), [{ turn: 3, name: "A", rejected: true }]);
  assert.equal(records, recordPredictions ? 7 : 0);
  return simulatedSuccessfulPicks.join("");
}

for (const sameModel of [false, true]) {
  const kind = sameModel ? "same-model backend" : "cross-model";
  for (const [restoreOn, unrecordedPath] of [[4, "AABAAA"], [5, "AABBAA"], [6, "AABBBA"], [null, "AABBBB"]]) {
    test(`${kind}: restored exact eligibility @${restoreOn ?? "never"} keeps v1 prediction pin`, () => {
      assert.equal(quotaEpisode({ sameModel, restoreOn, recordPredictions: true }), "AABBBB");
      assert.equal(quotaEpisode({ sameModel, restoreOn, recordPredictions: false }), unrecordedPath);
    });
  }
  for (const [restoreOn, expected] of [[4, "AABAAA"], [5, "AABBAA"], [6, "AABBBA"]]) {
    test(`${kind}: explicit A-only grant @${restoreOn} forces return and retains A`, () => {
      assert.equal(quotaEpisode({ sameModel, restoreOn, recordPredictions: true, forceA: true }), expected);
    });
  }
}
