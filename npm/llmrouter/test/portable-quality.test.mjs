/** Shared golden vectors preserve each runtime's historical v1 feature encoding. */
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  BackendRegistry, BackendSpec, CHECKPOINT_FORMAT, FEATURE_NAMES, Message,
  PolicyEngine, PORTABLE_CHECKPOINT_FORMAT, PriceCard, PriceRegistry,
  QualityModel, RoutingRequest, WorkloadClass, extractFeatures,
} from "../dist/index.js";

const fixture = JSON.parse(readFileSync(new URL(
  "../../../llmrouter/tests/fixtures/quality-features.json", import.meta.url), "utf8"));

function close(actual, expected) {
  assert.ok(Math.abs(actual - expected) <= 1e-12, `${actual} != ${expected}`);
}

for (const c of fixture.cases) {
  test(`quality feature encoding: ${c.label}`, () => {
    assert.deepEqual(FEATURE_NAMES, fixture.feature_names);
    const req = RoutingRequest.fromPayload(c.request);
    const legacy = extractFeatures(req, req.workload);
    const portable = extractFeatures(req, req.workload, PORTABLE_CHECKPOINT_FORMAT);
    for (let i = 0; i < FEATURE_NAMES.length; i++) {
      close(legacy[i], c.node_v1[i]);
      close(portable[i], c.portable_v2[i]);
    }
  });
}

function checkpoint(format) {
  return {format, feature_names: FEATURE_NAMES, shrinkage_k: 20,
    heads: {a: {bias: -.36, weights: [...Array(16).fill(0), 1], samples: 100}}};
}

for (const [format, expected, predicted] of [
  [CHECKPOINT_FORMAT, "a", .5359966368166116],
  [PORTABLE_CHECKPOINT_FORMAT, "b", .4754623530695665],
]) {
  test(`${format} selects its feature encoder at the reproduced model boundary`, () => {
    const model = QualityModel.fromJson(checkpoint(format));
    assert.equal(model.checkpointFormat, format);
    const prices = new PriceRegistry(new Map(["a", "b"].map(m => [m, new PriceCard(m, 1, 1)])));
    const backends = new BackendRegistry([new BackendSpec("provider", {models: ["a", "b"]})]);
    const engine = new PolicyEngine(prices, backends, undefined, undefined, undefined, model);
    const result = engine.decide(RoutingRequest.fromPayload(fixture.cases[1].request));
    assert.equal(result.modelId, expected);
    const byModel = new Map(result.candidates.map(c => [c.modelId, c.quality]));
    close(byModel.get("a"), predicted);
    close(byModel.get("b"), .5);
  });
}

test("portable encoder rejects unsafe tool numbers and unpaired surrogates", () => {
  for (const number of [Infinity, NaN, 2 ** 53]) {
    const req = RoutingRequest.fromPayload({messages: [{role: "user", content: "hi"}],
      tools: [{name: "calc", number}]});
    assert.throws(() => extractFeatures(req, WorkloadClass.Chat, PORTABLE_CHECKPOINT_FORMAT), /finite numbers and safe integers/);
  }
  const req = new RoutingRequest([new Message("user", "bad \ud800")]);
  assert.throws(() => extractFeatures(req, WorkloadClass.Chat, PORTABLE_CHECKPOINT_FORMAT), /Unicode scalar strings/);
});

test("portable checkpoint rejects malformed numeric heads and unknown formats", () => {
  for (const [field, value] of [["samples", 1.5], ["samples", "2"], ["samples", -1],
    ["bias", "0"], ["weights", Array(16).fill(0)]]) {
    const bad = checkpoint(PORTABLE_CHECKPOINT_FORMAT);
    bad.heads.a[field] = value;
    assert.throws(() => QualityModel.fromJson(bad), /portable checkpoint/);
  }
  assert.throws(() => QualityModel.fromJson({...checkpoint(PORTABLE_CHECKPOINT_FORMAT), shrinkage_k: 0}), /shrinkage_k/);
  assert.throws(() => QualityModel.fromJson(checkpoint("llmrouter-quality-unknown")), /format/);
});
