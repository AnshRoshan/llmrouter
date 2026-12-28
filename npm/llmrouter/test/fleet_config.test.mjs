import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { MAX_CONFIG_BYTES, loadFleet, parseFleet, parseFleetJson, rejectDuplicateKeys } from "../dist/fleet_config.js";
import { PolicyEngine, RoutingRequest, PriceRegistry } from "../dist/index.js";

const FIXTURE = fileURLToPath(new URL("../../../docs/fleet-config.example.json", import.meta.url));
const RAW = readFileSync(FIXTURE, "utf8");
const config = () => JSON.parse(RAW);

test("shared fleet fixture builds explicit registries and routes exact pairs", () => {
  const {prices, backends} = loadFleet(FIXTURE);
  assert.deepEqual(prices.ids(), ["example/cloud-large", "example/local-small"]);
  assert.deepEqual(backends.ids(), ["cloud-region-a", "local-region-a"]);
  assert.equal(backends.candidatesFor("unknown-model").length, 0);
  assert.equal(backends.spec("cloud-region-a").supports("example/local-small"), false);
  const large = prices.require("example/cloud-large");
  assert.ok(Math.abs(large.inputCost(1000) - .004) < 1e-10);
  assert.ok(Math.abs(large.cacheReadCost(1000) - .0004) < 1e-10);
  assert.ok(Math.abs(large.cacheWriteCost(1000, "1h") - .008) < 1e-10);
  assert.equal(large.contextWindow, 200000);
  assert.equal(large.quality("code"), .9);
  const engine = new PolicyEngine(prices, backends);
  const messages = [{role: "user", content: "test"}];
  const tool = engine.decide(RoutingRequest.fromPayload({
    messages, workload: "chat", session_id: "fixture-tools",
    constraints: {require_tools: true},
  }));
  assert.deepEqual([tool.modelId, tool.backendId], ["example/cloud-large", "cloud-region-a"]);
  const local = engine.decide(RoutingRequest.fromPayload({
    messages, workload: "chat", session_id: "fixture-local",
    constraints: {allowed_models: ["example/local-small"]},
  }));
  assert.deepEqual([local.modelId, local.backendId], ["example/local-small", "local-region-a"]);
  assert.ok(new PriceRegistry().ids().some(id => id.startsWith("gpt")));
});

test("prices explicit, independent config instances, no bundled defaults", () => {
  const obj = config();
  obj.models[0].input_per_mtok = 0;
  obj.models[0].cache.read_mult = 0;
  const a = parseFleet(obj).prices;
  const b = parseFleet(config()).prices;
  assert.equal(a.require("example/cloud-large").inputPerMtok, 0);
  assert.equal(b.require("example/cloud-large").inputPerMtok, 4);
  assert.equal(a.get("gpt-4o"), undefined);
  assert.equal(a.require("example/cloud-large").taskCostMultiplier, 1);
  assert.equal(a.require("example/cloud-large").effectiveInputPerMtok(), 0);
});

test("malformed fleet data fails closed", () => {
  const edits = [
    d => d.schema = "invalid",
    d => d.models = [],
    d => d.backends = [],
    d => d.api_key = "never-log",
    d => d.models[0].input_per_mtok = -1,
    d => d.models[0].input_per_mtok = Infinity,
    d => d.models[0].input_per_mtok = true,
    d => d.models[0].input_per_mtok = 1e300,
    d => delete d.models[0].output_per_mtok,
    d => d.models[0].context_window = 1.5,
    d => d.models[0].context_window = 0,
    d => d.models[0].supports_tools = "false",
    d => delete d.models[0].quality_prior.chat,
    d => d.models[0].quality_prior.chat = 1.1,
    d => d.models[0].quality_prior.spam = .5,
    d => delete d.models[0].cache.write_mult_1h,
    d => d.models[0].cache.ttl_options = ["5m", "5m"],
    d => d.models[0].cache.ttl_options = ["5m"],
    d => Object.assign(d.models[0].cache, {ttl_options: ["1h"], supports_mixed_ttl: false, max_breakpoints: 1}),
    d => d.models[0].model_id = "https://user:pass@example.com",
    d => d.models[0].residency_tags = ["file:/var/private"],
    d => d.backends[0].backend_id = "user:pass@example.com",
    d => d.backends[0].backend_id = "HTTP:example.com",
    d => d.models[0].model_id = "*",
    d => d.models[0].model_id = "model\n",
    d => d.models.push({...d.models[0]}),
    d => d.backends.push({...d.backends[0]}),
    d => d.backends[0].models = [],
    d => d.backends[0].models = ["unknown"],
    d => d.backends[0].models = ["example/cloud-large", "example/cloud-large"],
    d => d.backends.pop(),
    d => d.backends[0].base_url = "http://example",
    d => d.backends[0].max_concurrency = 0,
    d => d.backends[0].timeout_s = 0,
    d => d.backends[0].cost_factor = null,
    d => d.models = new Array(2),
  ];
  edits.forEach((edit, i) => {
    const obj = config();
    edit(obj);
    assert.throws(() => parseFleet(obj), /fleet/, "invalid case " + i);
  });
});

test("URL-like identifiers rejected without echo", () => {
  const obj = config();
  const secret = "https://user:pass@example.com";
  obj.models[0].model_id = secret;
  obj.backends[0].models = [secret];
  assert.throws(() => parseFleet(obj), err => err instanceof Error &&
    /URL-like identifiers/.test(err.message) && !err.message.includes(secret));
});

test("identifiers allow explicit model versions and deployment revisions", () => {
  const obj = config();
  obj.models[0].model_id = "provider/model:version";
  obj.backends[0].models = ["provider/model:version"];
  obj.backends[0].backend_id = "gateway/backend@revision";
  const {prices, backends} = parseFleet(obj);
  assert.ok(prices.get("provider/model:version"));
  assert.ok(backends.spec("gateway/backend@revision"));
});

test("JSON rejects duplicate escaped keys and nonfinite values", () => {
  assert.throws(() => parseFleetJson('{"schema": "test", "schema": "test"}'),
    /duplicate JSON object field/);
  assert.throws(() => parseFleetJson('{"cache": {"read_mult": 1, "read_\\u006dult": 0}}'),
    /duplicate JSON object field/);
  for (const text of ['{"secret":"do not print"', '{"input": NaN}', '{"input": Infinity}']) {
    assert.throws(() => parseFleetJson(text), err => err instanceof Error &&
      !err.message.includes("do not print"));
  }
  assert.throws(() => parseFleetJson('{"secret": "do not print\ud800"}'), err =>
    err instanceof Error && err.message === "fleet: invalid UTF-8");
  assert.throws(() => parseFleetJson(" ".repeat(MAX_CONFIG_BYTES + 1)), /exceeds/);
});

test("duplicate scanner handles large escaped strings and scoped keys without regex matching", () => {
  // Braces, apparent keys, quotes and backslashes inside a string are not
  // structural tokens. Include long escape runs, non-BMP and BMP characters.
  const value = JSON.stringify('\\"{\"key\":[]}:,é🙂\n\t'.repeat(16_384));
  const gap = " \t\r\n".repeat(16_384);
  const raw = `{"key":${value},"items":[{"key":1},{"k\\u0065y":2}],` +
    `"face🙂"${gap}:3,"__proto__":4,"constructor":5}`;
  assert.ok(Buffer.byteLength(raw) < MAX_CONFIG_BYTES);
  assert.doesNotThrow(() => JSON.parse(raw));
  assert.doesNotThrow(() => rejectDuplicateKeys(raw));
  // Repeat the exact decoded key, across literal/escaped surrogate spellings.
  const repeated = raw.slice(0, -1) + ',"face\\uD83D\\uDE42":6}';
  assert.doesNotThrow(() => JSON.parse(repeated));
  assert.throws(() => rejectDuplicateKeys(repeated), /duplicate JSON object field/);
  assert.throws(() => rejectDuplicateKeys('{"rows":[{"a/b":1,"a\\/b":2}]}'),
    /duplicate JSON object field/);
  assert.throws(() => rejectDuplicateKeys('{"__proto__":1,"__proto__":2}'),
    /duplicate JSON object field/);
  // A defensive failure at EOF rather than retrying from escaped quotes.
  // Normal callers reject malformed JSON during their initial JSON.parse.
  const unterminated = '["' + '\\"'.repeat(8_192);
  assert.throws(() => rejectDuplicateKeys(unterminated), /invalid JSON/);
});

test("bounded fleet file loader accepts padded escaped keys and rejects duplicate or invalid UTF-8", t => {
  const dir = mkdtempSync(join(tmpdir(), "llmrouter-fleet-linear-"));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  const file = join(dir, "fleet.json");
  const encoded = RAW.replace('"schema"', '"sch\\u0065ma"' + " \t\r\n".repeat(16_384));
  const padded = encoded + " ".repeat(MAX_CONFIG_BYTES - Buffer.byteLength(encoded));
  assert.equal(Buffer.byteLength(padded), MAX_CONFIG_BYTES);
  assert.deepEqual(parseFleetJson(padded).prices.ids(), loadFleet(FIXTURE).prices.ids());
  writeFileSync(file, padded);
  assert.deepEqual(loadFleet(file).backends.ids(), loadFleet(FIXTURE).backends.ids());
  writeFileSync(file, padded + " ");
  assert.throws(() => loadFleet(file), /exceeds 1 MiB/);
  writeFileSync(file, encoded.replace('"sch\\u0065ma"', '"schema":"llmrouter-fleet-v1","sch\\u0065ma"'));
  assert.throws(() => loadFleet(file), /duplicate JSON object field/);
  writeFileSync(file, Buffer.concat([Buffer.from(RAW), Buffer.from([0xc0, 0xaf])]));
  assert.throws(() => loadFleet(file), {message: "fleet: invalid UTF-8"});
});
