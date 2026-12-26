/**
 * The checked-in website engine is the public demo, independently of npm dist.
 * Exercise its real rendering and Route callback with a minimal DOM stub.
 */
import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { createContext, runInContext } from "node:vm";
import { PriceRegistry } from "../assets/engine/pricing.js";
import { chooseTtlBySegment } from "../assets/engine/economics.js";
import { SegmentKind } from "../assets/engine/types.js";

const prices = new PriceRegistry();
let caseId = 0;

async function mountDemo(t, overrides = {}) {
  const controls = new Map();
  for (const [id, value] of Object.entries({
    "demo-prompt": "short prompt",
    "demo-system": "",
    "demo-session": "session-short",
    "demo-workload": "Chat",
    "demo-gap": "60",
    "demo-pool": "openai",
    "demo-route": "",
    "demo-out": "",
    ...overrides,
  })) {
    const listeners = new Map();
    controls.set(id, {
      value, innerHTML: "",
      addEventListener(event, handler) { listeners.set(event, handler); },
      click() { listeners.get("click")?.(); },
    });
  }
  const saved = globalThis.document;
  globalThis.document = { getElementById: (id) => controls.get(id) };
  t.after(() => {
    if (saved === undefined) delete globalThis.document;
    else globalThis.document = saved;
  });
  // Each case starts with a fresh module-local simulated engine, like a
  // freshly opened website page.
  await import(`../demo.js?pricing-case=${++caseId}`);
  const output = () => controls.get("demo-out").innerHTML;
  return {
    output,
    set(id, value) { controls.get(id).value = value; },
    route() {
      controls.get("demo-route").click();
      assert.doesNotMatch(output(), /unroutable/);
    },
  };
}

function rowFor(html, model) {
  const row = html.split('<div class="demo-row').slice(1)
    .find((part) => part.includes(`<span class="dr-name">${model}<span class="dr-at">`));
  assert.ok(row, `visible candidate ${model}`);
  return row;
}

function quoteFor(html, model) {
  const price = rowFor(html, model).match(/<span class="dr-c">\$([0-9.]+)<\/span>/);
  assert.ok(price, "candidate shows its modeled quote");
  return Number(price[1]);
}

function selected(html) {
  const pair = html.match(/<div class="dh-model">([^<]+)<span class="dh-at">@([^<]+)<\/span>/);
  assert.ok(pair, "selected pair is rendered");
  return { modelId: pair[1], backendId: pair[2] };
}

test("deployed demo charges fresh uncached user input in its actual visible quote", async (t) => {
  const demo = await mountDemo(t);
  const model = "gpt-mini-class";
  const card = prices.require(model);
  const before = quoteFor(demo.output(), model);
  const long = "x".repeat(40_000);
  demo.set("demo-prompt", long);
  demo.set("demo-session", "session-long");
  demo.route();
  const after = quoteFor(demo.output(), model);
  const freshTokens = Math.floor(long.length / 4) - Math.floor("short prompt".length / 4);
  const expectedIncrease = card.inputCost(freshTokens) * card.taskCostMultiplier;
  assert.ok(after > before, "a much longer fresh input must increase the quote");
  // The UI rounds to five decimals: compare the difference with that precision.
  assert.ok(Math.abs(after - before - expectedIncrease) < .000011,
    `expected about ${expectedIncrease} more, got ${after - before}`);
  assert.match(demo.output(), /est \/ turn/);
  assert.match(demo.output(), /No live cache hits or billed costs are measured/);
});

test("sub-minimum prefix is reused as a session but never shows cache affinity or discount", async (t) => {
  const min = Math.min(...prices.ids().filter((id) => id.startsWith("gpt"))
    .map((id) => prices.require(id).cache.minCacheableTokens));
  const below = Math.max(1, min - 100);
  const demo = await mountDemo(t, {
    "demo-system": "s".repeat(below * 4), "demo-session": "sub-minimum",
  });
  const { modelId } = selected(demo.output());
  assert.ok(below < prices.require(modelId).cache.minCacheableTokens);
  const before = quoteFor(demo.output(), modelId);
  demo.route();
  assert.match(demo.output(), /session reused/);
  assert.doesNotMatch(demo.output(), /class="dr-af"/);
  assert.equal(quoteFor(demo.output(), modelId), before);
});

test("eligible prefix can demonstrate simulated warm affinity", async (t) => {
  const candidateMinima = prices.ids().filter((id) => id.startsWith("claude") || id.startsWith("gpt"))
    .map((id) => prices.require(id).cache.minCacheableTokens);
  const eligibleTokens = Math.max(...candidateMinima) + 200;
  const demo = await mountDemo(t, {
    "demo-system": "s".repeat(eligibleTokens * 4), "demo-session": "eligible",
    "demo-pool": "all",
  });
  const chosen = selected(demo.output());
  assert.ok(eligibleTokens >= prices.require(chosen.modelId).cache.minCacheableTokens);
  demo.route();
  assert.match(demo.output(), /session reused/);
  assert.match(rowFor(demo.output(), chosen.modelId), /class="dr-af">aff [1-9][0-9]*%/);
  demo.set("demo-session", "unseen-session");
  demo.route();
  assert.match(demo.output(), /class="s-chip">new session</);
});

test("sticky pool change displays TTL from the actually selected model", async (t) => {
  const prefixTokens = 1_050, gap = 330;
  const demo = await mountDemo(t, {
    "demo-system": "s".repeat(prefixTokens * 4), "demo-session": "sticky-ttl",
    "demo-pool": "anthropic", "demo-gap": String(gap),
  });
  assert.equal(selected(demo.output()).backendId, "anthropic");
  demo.set("demo-pool", "all");
  demo.route();
  const choice = selected(demo.output());
  const rankedFirst = demo.output().match(/<span class="dr-name">([^<]+)<span class="dr-at">/);
  assert.ok(rankedFirst, "visible ranked candidate exists");
  assert.equal(choice.backendId, "anthropic");
  assert.notEqual(choice.modelId, rankedFirst[1], "fixture must retain a non-leading pinned pair");
  const expected = chooseTtlBySegment(prices.require(choice.modelId).cache,
    new Map([[SegmentKind.System, prefixTokens]]), gap, 0).get(SegmentKind.System);
  if (expected !== undefined) {
    assert.ok(demo.output().includes(`<span class="t-chip">system <b>${expected}</b></span>`),
      `selected ${choice.modelId} needs TTL ${expected}`);
  } else {
    assert.doesNotMatch(demo.output(), /<span class="t-chip">system <b>/);
  }
});


test("secondary shipped browser bundle also prices full input and refuses sub-minimum warmth", () => {
  // This IIFE is another deployed browser surface. Load its generated bytes,
  // not a direct import from npm/dist, without a network or provider.
  const context = createContext({ performance, TextEncoder, TextDecoder });
  const source = readFileSync(new URL("../assets/llmrouter-demo.js", import.meta.url), "utf8");
  runInContext(source, context);
  const demo = context.LLMRouterDemo.createDemoEngine();
  const quote = (result) => result.candidates.find((c) => c.modelId === "gpt-mini-class").costUsd;
  const short = demo.route({ prompt: "hi", workload: "chat",
    sessionId: "bundle-short", modelPool: "openai" });
  const long = demo.route({ prompt: "x".repeat(40_000), workload: "chat",
    sessionId: "bundle-long", modelPool: "openai" });
  assert.ok(quote(long) > quote(short));
  const min = Math.min(...prices.ids().filter((id) => id.startsWith("gpt"))
    .map((id) => prices.require(id).cache.minCacheableTokens));
  const below = Math.max(1, min - 100);
  const input = { prompt: "hi", workload: "chat", system: "s".repeat(below * 4),
    sessionId: "bundle-cold", modelPool: "openai" };
  demo.route(input);
  const repeated = demo.route(input);
  assert.equal(repeated.reusedSession, true);
  assert.ok(repeated.candidates.every((c) => !c.warm && c.affinity === 0));
});
