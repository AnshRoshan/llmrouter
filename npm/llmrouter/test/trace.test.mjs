/**
 * Tests for the v1 observability surface in TS: rotation + sampling + redact
 * (the Python sink's storage contract), request-id correlation, and the
 * /metrics + /ui sidecar endpoints. The Python side of every contract lives
 * in llmrouter/tests/test_trace_v1.py.
 */
import test from "node:test";
import assert from "node:assert/strict";
import { existsSync, readFileSync, unlinkSync } from "node:fs";
import { gunzipSync } from "node:zlib";
import { tmpdir } from "node:os";
import { join } from "node:path";

import {
  TraceSink,
  createDecideServer,
  metricsText,
  renderLiveHtml,
  PolicyEngine,
  PriceRegistry,
  BackendRegistry,
  BackendSpec,
  DeploymentClass,
  WorkloadResolver,
} from "../dist/index.js";

function makeEngine() {
  const prices = new PriceRegistry();
  const ids = prices.ids();
  const backends = new BackendRegistry([
    new BackendSpec("anthropic", {
      deployment: DeploymentClass.Api,
      models: ids.filter((m) => m.startsWith("claude")), priority: 0,
    }),
    new BackendSpec("openai", {
      deployment: DeploymentClass.Api,
      models: ids.filter((m) => m.startsWith("gpt")), priority: 1,
    }),
  ]);
  return new PolicyEngine(prices, backends, new WorkloadResolver());
}

function tmpName(tag) {
  return join(tmpdir(), `llmrouter-ts-${tag}-${process.pid}-${Date.now()}.jsonl`);
}

function rowsOf(path) {
  return readFileSync(path, "utf8").trim().split("\n")
    .filter((l) => l.trim()).map((l) => JSON.parse(l));
}

test("sink: envelope, annotate, redact", () => {
  const path = tmpName("basic");
  const sink = new TraceSink(path, 32 * 1024 * 1024, 10, 1, true);
  sink.annotate({ request_id: "gw-9" });
  sink.write("decision", { model_id: "gpt-mini-class", text: "my secret prompt" });
  sink.close();
  const rows = rowsOf(path);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].schema, "llmrouter-trace-v1");
  assert.equal(rows[0].request_id, "gw-9"); // annotation rides the next event
  assert.equal(rows[0].model_id, "gpt-mini-class");
  assert.equal(rows[0].text.length, 16); // redacted to sha256 prefix
  assert.ok(!rows[0].text.includes("secret"));
  unlinkSync(path);
});

test("sink: rotation gzips closed segments and keeps maxFiles", () => {
  const path = tmpName("rot");
  const sink = new TraceSink(path, 1024, 3); // ~1KB active, 3 history slots
  // Each decision row is ~700B: 20 decisions force many rotations.
  const engine = makeEngine();
  for (let i = 0; i < 20; i++) {
    sink.write("decision", {
      model_id: "gpt-frontier-class",
      text: `rotate me ${i} ${"x".repeat(60)}`,
    });
  }
  sink.close();

  const segment = (i) => path.slice(0, -6) + `.${i}.jsonl.gz`;
  assert.ok(existsSync(segment(1)) && existsSync(segment(2)));
  assert.ok(!existsSync(segment(4)), "retention cap honored");
  const seg1 = JSON.parse(
    gunzipSync(readFileSync(segment(1))).toString("utf8").trim().split("\n")[0]);
  assert.equal(seg1.event, "decision");
  // The surviving recorder is a TAIL: newest event present and valid.
  const active = rowsOf(path);
  assert.ok(active.length >= 1 && active.at(-1).text.startsWith("rotate me 19"));
  // cleanup
  for (const p of [segment(1), segment(2), segment(3), path]) {
    if (existsSync(p)) unlinkSync(p);
  }
});

test("sink: sampling traces every nth decision", () => {
  const path = tmpName("sample");
  const sink = new TraceSink(path, 32 * 1024 * 1024, 10, 3);
  for (let i = 0; i < 9; i++) sink.write("decision", { model_id: "m", text: `d${i}` });
  for (let i = 0; i < 5; i++) sink.write("usage", { model_id: "m", cost_usd: 0.01 });
  sink.close();
  const rows = rowsOf(path);
  const decisions = rows.filter((r) => r.event === "decision");
  const usages = rows.filter((r) => r.event === "usage");
  assert.equal(decisions.length, 3); // 1st, 4th, 7th
  assert.equal(usages.length, 5);    // sampling never drops the bill
  unlinkSync(path);
});

test("sidecar: /metrics and /ui answer with valid content", async () => {
  const sc = createDecideServer({ engine: makeEngine() });
  const port = 19000 + (process.pid % 2000);
  await new Promise((resolve) => sc.server.listen(port, "127.0.0.1", resolve));
  try {
    await fetch(`http://127.0.0.1:${port}/decide`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        messages: [{ role: "user", content: "hi" }],
        workload: "chat", session_id: "s1", request_id: "gw-77",
      }),
    }).then((r) => {
      assert.equal(r.headers.get("x-request-id"), "gw-77");
      return r.json();
    });

    const metrics = await fetch(`http://127.0.0.1:${port}/metrics`)
      .then((r) => r.text());
    assert.match(metrics, /# TYPE llmrouter_decisions_total counter/);
    assert.match(metrics, /llmrouter_decisions_total 1/);
    assert.match(metrics, /llmrouter_cache_hit_rate/);
    assert.match(metrics, /llmrouter_backend_circuit_open\{backend="openai"\}/);

    const ui = await fetch(`http://127.0.0.1:${port}/ui`).then((r) => {
      assert.match(r.headers.get("content-type") ?? "", /text\/html/);
      return r.text();
    });
    assert.match(ui, /meta http-equiv='refresh' content='5'/);
    assert.match(ui, /estimated cost/);
    assert.match(ui, /cache hit rate by workload source/);
  } finally {
    sc.server.close();
  }
});

test("renderers handle an empty engine without throwing", () => {
  const engine = makeEngine();
  const stats = {
    decisions: 0, estimated_cost_usd: 0, misroutes: 0,
    sessions: engine.sessions.stats(),
    backends: {},
    fingerprints: 0, volatile_clients: [],
  };
  const metrics = metricsText(stats);
  assert.match(metrics, /llmrouter_decisions_total 0/);
  const html = renderLiveHtml(stats);
  assert.match(html, /no observed sessions yet/);
});
