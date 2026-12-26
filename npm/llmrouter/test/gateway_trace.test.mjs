import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { join } from "node:path";
import { tmpdir } from "node:os";
import {
  TraceSink, gatewayExplanation, GATEWAY_EXPLANATION_FORMAT, decisionFields,
  usageFields, buildEngine, createDecideServer, Message, RoutingRequest,
} from "../dist/index.js";

function tracePath(t) {
  const dir = mkdtempSync(join(tmpdir(), "llmrouter-gateway-trace-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return join(dir, "trace.jsonl");
}

function rowsOf(path) {
  return readFileSync(path, "utf8").trim().split("\n").map(JSON.parse);
}

test("sampled or cancelled annotations cannot leak into subsequent events", (t) => {
  const path = tracePath(t);
  const sink = new TraceSink(path, 32 * 1024 * 1024, 10, 2);
  sink.annotate({ request_id: "first" });
  sink.write("decision", {});
  sink.annotate({ request_id: "sampled-out" });
  sink.write("decision", {});
  sink.write("usage", {});
  sink.write("decision", {});
  try {
    sink.annotate({ request_id: "failed-decision" });
    throw new Error("no eligible candidates");
  } catch {
    // no event written
  } finally {
    sink.clearAnnotation();
  }
  sink.write("usage", {});
  sink.close();
  assert.deepEqual(rowsOf(path).map((r) => [r.event, r.request_id ?? null]), [
    ["decision", "first"], ["usage", null], ["decision", null], ["usage", null],
  ]);
});

test("decision trace picks economics for the selected pair, not candidate[0]", () => {
  const req = new RoutingRequest([new Message("user", "test")]);
  const decision = buildEngine().decide(req);
  assert.ok(decision.candidates.length > 1);
  const actual = decision.candidates[1];
  // Sticky policy may deliberately select a non-leading ranked pair.
  decision.modelId = actual.modelId;
  decision.backendId = actual.backendId;
  const picked = decisionFields(req, decision).picked;
  assert.equal(picked.score, actual.score);
  assert.equal(picked.cost_usd, actual.costUsd);
  assert.equal(picked.switch_cost_usd, actual.switchCostUsd);
  decision.backendId = "not-a-candidate";
  assert.equal(decisionFields(req, decision).picked, null);
});

test("gateway explanation allowlist is bounded and preserves selected/backend identity", () => {
  const privateText = "SENSITIVE text not for gateway logs";
  const first = {
    model_id: "model-one", backend_id: "backend-a", score: .9, quality: .8,
    cost_usd: .02, latency_ms: 500, affinity: 0, switch_cost_usd: .01,
    reasons: [privateText],
  };
  const selected = {
    ...first, backend_id: "backend-b", score: .4, cost_usd: .01, affinity: .6,
    switch_cost_usd: NaN,
  };
  const payload = {
    model_id: "model-one", backend_id: "backend-b", workload: "chat",
    workload_source: "explicit_tag", workload_confidence: .95,
    is_first_turn: false, reused_session: true, switched: false, stranded: true,
    ttl_by_segment: { system: "1h", history: "5m", [privateText]: "5m", user: privateText },
    request_id: privateText, sticky_key: privateText, session_key: privateText,
    reasons: [privateText], messages: [privateText], client_id: privateText,
    cost_usd: 12345, latency_ms: 2000, cache_read_tokens: 999,
    candidates: [first, selected, ...Array(1000).fill(first)],
  };
  const log = gatewayExplanation(payload, "gw-0001");
  assert.deepEqual(log, {
    schema: GATEWAY_EXPLANATION_FORMAT,
    request_id: "gw-0001", model_id: "model-one", backend_id: "backend-b",
    workload: "chat", workload_source: "explicit_tag", workload_confidence: .95,
    is_first_turn: false, reused_session: true, switched: false, stranded: true,
    ttl_recommendation: { system: "1h", history: "5m" }, candidate_count: 1002,
    selected: {
      model_id: "model-one", backend_id: "backend-b", score: .4,
      estimated_quality: .8, estimated_cost_usd: .01, estimated_latency_ms: 500,
      affinity: .6, estimated_switch_cost_usd: null,
    },
    ranked_alternative: {
      model_id: "model-one", backend_id: "backend-a", score: .9,
      estimated_quality: .8, estimated_cost_usd: .02, estimated_latency_ms: 500,
      affinity: 0, estimated_switch_cost_usd: .01,
    },
  });
  const encoded = JSON.stringify(log);
  assert.ok(!encoded.includes(privateText));
  assert.ok(encoded.length < 1500);
  assert.equal(gatewayExplanation(payload).request_id, null);
});

test("gateway explanation does not invent missing candidates or measurements", () => {
  const payload = {
    model_id: "a".repeat(129), backend_id: "backend\n",
    workload: "arbitrary prompt", workload_confidence: true,
    candidates: [{ model_id: "other", backend_id: "b", score: Infinity }],
  };
  const log = gatewayExplanation(payload, "bad request\n");
  assert.equal(log.model_id, null);
  assert.equal(log.backend_id, null);
  assert.equal(log.request_id, null);
  assert.equal(log.workload, null);
  assert.equal(log.workload_confidence, null);
  assert.equal(log.selected, null);
  assert.equal(log.ranked_alternative.score, null);
  assert.equal(log.ranked_alternative.estimated_latency_ms, null);
  assert.equal(gatewayExplanation(null).candidate_count, null);
});

test("usage correlation only when the actual outcome is explicitly known", () => {
  const usage = { inputTokens: 10, outputTokens: 3 };
  const row = usageFields("session", "model", usage, null);
  assert.ok(!("request_id" in row) && !("backend_id" in row));
  const explicit = usageFields("session", "actual-model", usage, null, {
    request_id: "previous-turn", backend_id: "actual-backend",
  });
  assert.equal(explicit.request_id, "previous-turn");
  assert.equal(explicit.backend_id, "actual-backend");
  assert.equal(explicit.cost_usd, null);
});

test("actual HTTP decision provides a safe gateway explanation and sampled trace", async (t) => {
  const path = tracePath(t);
  const sidecar = createDecideServer({ engine: buildEngine(), tracePath: path,
    traceSampleRate: 2, traceRedact: true });
  await new Promise((resolve) => sidecar.server.listen(0, "127.0.0.1", resolve));
  const url = "http://127.0.0.1:" + sidecar.server.address().port + "/decide";
  const post = async (requestId) => {
    const body = { messages: [{ role: "user", content: "example private prompt" }],
      session_id: "gateway-session", ...(requestId ? { request_id: requestId } : {}) };
    const response = await fetch(url, { method: "POST",
      headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("x-request-id"), requestId ?? null);
    return response.json();
  };
  try {
    const first = await post("gateway-1");
    await post("sampled-out");
    const last = await post();
    const log = gatewayExplanation(first, "gateway-1");
    assert.equal(log.selected.model_id, first.model_id);
    assert.equal(log.selected.backend_id, first.backend_id);
    assert.ok(gatewayExplanation(last).selected !== null);
    assert.ok(!JSON.stringify(log).includes("example private prompt"));
  } finally {
    await new Promise((resolve) => sidecar.server.close(resolve));
    sidecar.trace?.close();
  }
  assert.deepEqual(rowsOf(path).filter((r) => r.event === "decision")
    .map((r) => r.request_id ?? null), ["gateway-1", null]);
});


test("explicit misses and 1h writes are optional, distinct provider counters", () => {
  const usage = { inputTokens: 100, cacheReadTokens: 20, cacheWriteTokens: 0,
    cacheMissTokens: 80, cacheWrite1hTokens: 0 };
  const row = usageFields("session", "implicit-cache", usage, null);
  assert.equal(row.cache_miss_tokens, 80);
  assert.equal(row.cache_write_tokens, 0);
  assert.equal(row.cache_write_1h_tokens, 0);
  assert.equal(usageFields("session", "legacy-model", {}, null).cache_miss_tokens, undefined);
});
