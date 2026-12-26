import assert from "node:assert/strict";
import test from "node:test";
import { buildEngine, createDecideServer, metricsText, renderLiveHtml } from "../dist/index.js";

test("legacy numeric stats cannot manufacture measured zero", () => {
  const stats = { estimated_cost_usd: 0 };
  assert.match(renderLiveHtml(stats), /estimated cost subtotal<\/div><div class='v acc'>unknown/);
  assert.match(metricsText(stats), /llmrouter_cost_estimate_available 0/);
  assert.doesNotMatch(metricsText(stats), /llmrouter_cost_usd_total/);
});

test("invalid direct price card cannot produce a positive-looking subtotal", async () => {
  const engine = buildEngine();
  const sidecar = createDecideServer({ engine });
  await new Promise((resolve) => sidecar.server.listen(0, "127.0.0.1", resolve));
  const base = "http://127.0.0.1:" + sidecar.server.address().port;
  const body = {
    messages: [{ role: "user", content: "example" }],
    workload: "chat", session_id: "test-cost",
    constraints: { allowed_models: ["gpt-mini-class"] },
  };
  const post = (extra = {}) => fetch(base + "/decide", {
    method: "POST", headers: {"content-type": "application/json"},
    body: JSON.stringify({ ...body, ...extra }),
  });
  try {
    assert.equal((await post()).status, 200);
    const card = engine.prices.require("gpt-mini-class");
    const originalInput = card.inputPerMtok, originalOutput = card.outputPerMtok;
    // Direct JS registry configuration can bypass the fleet loader's rate
    // validation. A negative rate could be hidden by a positive output cost.
    card.inputPerMtok = -1;
    card.outputPerMtok = 100;
    assert.equal((await post({ observed_usage: { input_tokens: 1, output_tokens: 999 } })).status, 200);
    let stats = await fetch(base + "/stats").then((result) => result.json());
    assert.equal(stats.cost_estimate.subtotal_usd, null);
    assert.equal(stats.cost_estimate.unpriced_rows, 1);
    card.inputPerMtok = originalInput;
    card.outputPerMtok = originalOutput;
    assert.equal((await post({ observed_usage: { input_tokens: 0 } })).status, 200);
    stats = await fetch(base + "/stats").then((result) => result.json());
    assert.equal(stats.cost_estimate.subtotal_usd, 0);
    assert.equal(stats.cost_estimate.priced_rows, 1);
    assert.equal(stats.cost_estimate.complete, false);
  } finally {
    await new Promise((resolve) => sidecar.server.close(resolve));
  }
});
