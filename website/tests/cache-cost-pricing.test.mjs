/** Shared synthetic ledger, actual SDK-derived JS pricing/economics, no provider calls.
 * CI syncs these modules from the fresh Node SDK before running website tests. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { CacheSemantics, PairTariff, PriceCard, PriceRegistry } from "../assets/engine/pricing.js";
import { BackendRegistry } from "../assets/engine/backends.js";
import { PolicyEngine } from "../assets/engine/policy.js";
import { prefixCost } from "../assets/engine/economics.js";

const read = (path) => JSON.parse(readFileSync(new URL(path, import.meta.url), "utf8"));
const work = read("../../llmrouter/eval/trials/cache-cost-v1.json");
const oracle = read("../../llmrouter/tests/fixtures/cache-cost-oracle-v1.json");
const rateKeys = ["input_per_mtok", "cache_read_per_mtok", "cache_write_5m_per_mtok",
  "cache_write_1h_per_mtok", "output_per_mtok"];
const m = work.fleet.models[0], sem = m.cache;
const card = new PriceCard(m.model_id, m.input_per_mtok, m.output_per_mtok,
  new CacheSemantics(sem.read_mult, sem.write_mult_5m, sem.write_mult_1h, sem.min_cacheable_tokens,
    sem.ttl_options, sem.ttl_refreshes_on_hit, sem.supports_mixed_ttl, sem.max_breakpoints));
const tariffs = work.fleet.pair_tariffs.map(t => new PairTariff(t.model_id, t.backend_id,
  t.input_per_mtok, t.output_per_mtok, t.cache_read_per_mtok, t.cache_write_5m_per_mtok,
  t.cache_write_1h_per_mtok));
const prices = new PriceRegistry(new Map([[card.modelId, card]]), tariffs);
const resolve = (backend) => prices.pairPrice(m.model_id, backend,
  work.fleet.backends.find(b => b.backend_id === backend).cost_factor);
const at = new Date(work.atUtc);
const charges = (p, factor, [ordinary, read, short, long, out]) =>
  [p.inputCost(ordinary, at), p.cacheReadCost(read, at), p.cacheWriteCost(short, "5m", at),
    p.cacheWriteCost(long, "1h", at), p.outputCost(out)].map(n => n * factor);
const near = (actual, expected, why) => assert.ok(Math.abs(actual - expected) < 1e-10, why);

test("actual JS exact pair prices and disjoint five-bucket hand anchors", () => {
  for (const [backend, expected] of Object.entries(oracle.laneRates)) {
    const [p, factor] = resolve(backend);
    assert.equal(factor, backend === "legacy" ? 1.5 : 1);
    const actual = charges(p, factor, Array(rateKeys.length).fill(1_000_000));
    for (const [i, dollars] of actual.entries()) near(dollars, expected[i] / 1000, `${backend} ${rateKeys[i]}`);
  }
  let checked = 0;
  for (const [name, backend, tokens, first] of oracle.anchors) {
    if (work.scenarios[name].plans[backend].unknownRate !== undefined) continue;
    const [p, factor] = resolve(backend);
    const dollars = charges(p, factor, tokens).reduce((a, b) => a + b, 0);
    near(dollars, first / 1e9, `${name} / ${backend}`);
    checked += 1;
  }
  assert.equal(checked, 23);
});

test("actual JS legacy helpers model a prefix write separately, not a sum of billed buckets", () => {
  const [a, factor] = resolve("A");
  assert.equal(a.cache.canCache(1000), false);
  const engine = new PolicyEngine(prices, new BackendRegistry());
  const turn = engine.estimateTurnCost(a, 100_000, 0, 5_000, at, 110_000) * factor;
  const write = prefixCost(a, 100_000, 1, "5m", at, 0, factor);
  near(turn, .390, "ordinary misses plus expected output");
  near(write, .375, "absolute cold write, not incremental premium");
  near(turn + write, .765, "incorrect if added");
  near(turn + write - a.inputCost(100_000, at) * factor, .465, "disjoint all-short write cost");
  near(prefixCost(a, 100_000, 1, "5m", at, 40_000, factor), .465, "cold mixed prefix");
});
