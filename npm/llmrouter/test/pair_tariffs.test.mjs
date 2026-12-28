import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync, mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  PairTariff, PriceCard, PriceRegistry, CacheSemantics, BackendRegistry, BackendSpec,
  PolicyEngine, RoutingRequest, SessionPolicy, WorkloadClass, WorkloadSource,
  prefixCost, breakEvenTurns, evaluateSwitch, parseFleet, parseFleetJson, createDecideServer,
} from "../dist/index.js";

const base = () => JSON.parse(readFileSync(fileURLToPath(new URL("../../../docs/fleet-config.example.json", import.meta.url)), "utf8"));
const LARGE = "example/cloud-large", OVERRIDE = "cloud-region-a", OTHER = "cloud-region-b";
const close = (actual, expected) => assert.ok(Math.abs(actual - expected) < 1e-10, `${actual} != ${expected}`);
function fleet() {
  const f = base();
  f.schema = "llmrouter-fleet-v2";
  f.backends[0].cost_factor = 19;
  f.backends.push({...f.backends[0], backend_id: OTHER, cost_factor: 2});
  f.pair_tariffs = [{model_id: LARGE, backend_id: OVERRIDE,
    input_per_mtok: 0, output_per_mtok: 2, cache_read_per_mtok: 3,
    cache_write_5m_per_mtok: 4, cache_write_1h_per_mtok: 8}];
  return f;
}

test("fleet-v2 is explicit, complete, exact, and strict", () => {
  const cfg = fleet(), {prices} = parseFleetJson(JSON.stringify(cfg));
  assert.equal(prices.hasPairTariffs, true);
  const original = prices.require(LARGE);
  const [a, factor] = prices.pairPrice(LARGE, OVERRIDE, 19);
  const [b, otherFactor] = prices.pairPrice(LARGE, OTHER, 2);
  assert.equal(factor, 1);
  assert.equal(otherFactor, 2);
  assert.equal(b, original);
  assert.equal(original.inputPerMtok, 4);
  assert.equal(a.inputPerMtok, 0);
  assert.equal(a.outputPerMtok, 2);
  assert.equal(a.cache, original.cache);
  assert.equal(a.contextWindow, original.contextWindow);
  assert.equal(a.supportsTools, original.supportsTools);
  assert.equal(a.quality("chat"), original.quality("chat"));
  assert.equal(a.inputCost(1000), 0);
  close(a.outputCost(1000), .002);
  close(a.cacheReadCost(1000), .003);
  close(a.cacheWriteCost(1000), .004);
  close(a.cacheWriteCost(1000, "1h"), .008);
  assert.equal(Object.isFrozen(a.pairTariff), true);
  assert.throws(() => { a.pairTariff.inputPerMtok = 100; }, TypeError);
  assert.throws(() => new PriceRegistry(new Map([[LARGE, a]])), /effective pair card/);
  assert.throws(() => prices.register(a), /effective pair card/);
  assert.throws(() => original.withPairTariff(new PairTariff("wrong", OVERRIDE, 0, 0, 0, 0, 0)), /model mismatch/);
  const externalMap = new Map([[LARGE, original]]);
  const injected = new PriceRegistry(externalMap);
  externalMap.set(LARGE, a);
  assert.throws(() => injected.pairPrice(LARGE, OTHER), /effective pair card/);
  assert.throws(() => new PriceRegistry(new Map([[LARGE, original]]), [a.pairTariff, a.pairTariff]), /duplicate pair tariff/);
  assert.throws(() => new PairTariff(LARGE, OVERRIDE, 0, 0, 0, false, 0), /rates/);
  const unmodified = parseFleet(base()).prices;
  assert.equal(unmodified.hasPairTariffs, false);
  assert.deepEqual(unmodified.pairPrice(LARGE, OVERRIDE, 19), [unmodified.require(LARGE), 19]);

  for (const mutate of [
    f => f.schema = "llmrouter-fleet-v1", f => delete f.pair_tariffs, f => f.pair_tariffs = [],
    f => f.pair_tariffs = null, f => f.pair_tariffs.push({...f.pair_tariffs[0]}),
    f => f.pair_tariffs[0].backend_id = "unknown", f => f.pair_tariffs[0].backend_id = "local-region-a",
    f => f.pair_tariffs[0].model_id = "unknown", f => f.pair_tariffs[0].input_per_mtok = true,
    f => f.pair_tariffs[0].cache_read_per_mtok = Infinity, f => f.pair_tariffs[0].output_per_mtok = 1e9 + 1,
    f => f.pair_tariffs[0].cache_write_5m_per_mtok = -1, f => f.pair_tariffs[0].output_per_mtok = null,
    f => delete f.pair_tariffs[0].cache_write_1h_per_mtok,
    f => f.pair_tariffs[0].api_key = "sensitive-value",
  ]) {
    const invalid = fleet(); mutate(invalid);
    assert.throws(() => parseFleet(invalid), err => /fleet/.test(err.message) && !err.message.includes("sensitive-value"));
  }
  const duplicateField = JSON.stringify(cfg).replace('"cache_read_per_mtok":3', '"cache_read_per_mtok":3,"cache_read_per_mtok":1');
  assert.throws(() => parseFleetJson(duplicateField), /duplicate JSON object field/);
});

test("exact absolute card works even with zero ordinary input and flat rate off-peak", () => {
  const old = new PriceCard("m", 10, 5, new CacheSemantics(.5, 1.25, 2, 1024, ["5m","1h"]),
    200000, true, false, undefined, undefined, {}, 800, 1, 1, .25, [[60, 120]]);
  const reg = new PriceRegistry(new Map([["m", old]]), [new PairTariff("m", "a", 0, 2, 3, 4, 8)]);
  const [absolute, factor] = reg.pairPrice("m", "a", 99);
  const [fallback, originalFactor] = reg.pairPrice("m", "b", 2);
  const offPeak = new Date("2026-12-22T03:00:00Z");
  assert.equal(factor, 1);
  assert.equal(originalFactor, 2);
  close(fallback.effectiveInputPerMtok(offPeak), 2.5);
  close(absolute.cacheReadCost(1000, offPeak), .003);
  close(absolute.cacheWriteCost(1000, "1h", offPeak), .008);
  // Mixed cold tier 75% * 4 + 25% * 8 plus two warm reads at 3 USD/M.
  close(prefixCost(absolute, 4000, 3, "5m", offPeak, 1000), .044);
  close(prefixCost(absolute, 4000, 3, "1h", offPeak), .056);
  assert.equal(prefixCost(absolute, 1000, 3, "1h", offPeak), 0);
  assert.throws(() => prefixCost(absolute, 4000, 3, "5m", offPeak, 0, 2), /unit cost factor/);
  const engine = new PolicyEngine(reg, new BackendRegistry());
  close(engine.estimateTurnCost(absolute, 10_000, .75, 500, offPeak, 20_000), .0235);
});

function routeReq(pairs, extra = {}, constraints = {}) {
  return RoutingRequest.fromPayload({messages: [{role:"user",content:"xxxx"}],
    workload:"chat", session_id:"request", ...extra,
    constraints:{allowed_pairs:pairs.map(([model_id,backend_id])=>({model_id,backend_id})),...constraints}});
}

test("candidate ranking, exact eligibility, cap and pacing use the same effective price", () => {
  const {prices, backends} = parseFleet(fleet());
  const engine = new PolicyEngine(prices, backends);
  const both = [[LARGE, OVERRIDE], [LARGE, OTHER]];
  const d = engine.decide(routeReq(both, {expected_turns:5}, {budget_remaining_usd:0}), 100, null, false);
  assert.equal(d.backendId, OVERRIDE);
  const a = d.candidates.find(c=>c.backendId===OVERRIDE), b = d.candidates.find(c=>c.backendId===OTHER);
  close(a.costUsd,.001);
  close(b.costUsd,.012008);
  assert.ok(a.reasons.includes("price_source=pair_tariff"));
  assert.ok(!b.reasons.includes("price_source=pair_tariff"));
  assert.ok(a.reasons.some(r=>r.includes("projected $0.0050")));
  assert.ok(b.reasons.some(r=>r.includes("projected $0.0600")));
  const cap = engine.decide(routeReq(both, {}, {max_cost_usd:.005}), 100, null, false);
  assert.deepEqual(cap.candidates.map(c=>c.backendId), [OVERRIDE]);
  const eligible = engine.decide(routeReq([[LARGE,OTHER]], {}, {max_cost_usd:.005}), 100, null, false);
  assert.equal(eligible.backendId, OTHER);
  assert.equal(eligible.candidates.length, 1);
  assert.ok(eligible.reasons.some(r=>r.includes("budget cap")));
  const noneFits = engine.decide(routeReq(both, {}, {max_cost_usd:0}), 100, null, false);
  assert.equal(noneFits.backendId, OVERRIDE);
});

function migration(gap, turns, mixed = false, overflow = false) {
  const sem = new CacheSemantics(.1,1.25,2,1024,["5m","1h"],true,true);
  const cur = new PriceCard("cur",3,1,sem,300000,true,false,undefined,undefined,{chat:.1});
  const tgt = new PriceCard("tgt",1,1,sem,300000,true,false,undefined,undefined,{chat:.99});
  const prices = new PriceRegistry(new Map([["cur",cur],["tgt",tgt]]), [
    new PairTariff("cur","current",0,0,3,2,2),
    new PairTariff("tgt","target",0,0,1,5,9),
    new PairTariff("cur","overflow",0,0,0,0,0),
  ]);
  const backends = new BackendRegistry([
    new BackendSpec("current",{models:["cur"],costFactor:19}),
    new BackendSpec("target",{models:["tgt"],costFactor:17}),
    new BackendSpec("overflow",{models:["cur"],costFactor:99}),
  ]);
  const e = new PolicyEngine(prices, backends);
  const messages = [{role:"system", content:"s".repeat(mixed?100000:200000)}];
  if (mixed) messages.push({role:"assistant",content:"a".repeat(100000)});
  messages.push({role:"user", content:"xxxx"});
  const r = routeReq([["cur",overflow?"overflow":"current"],["tgt","target"]],
    {messages,expected_gap_s:gap,expected_turns:turns});
  e.sessions.put(new SessionPolicy(r.stickyKey(),WorkloadClass.Chat,WorkloadSource.ExplicitTag,1,"cur","current",100),100);
  return e.decide(r, 101);
}

test("pair rates govern actual cross-model migration, mixed writes, and viable overflow stay", () => {
  // Current warm read = 3, target read = 1, cold writes = 5 / 9.
  // 50k prefix: 5m overhead $0.10, saving $0.10/turn; long overhead $0.30.
  for (const [gap, turns, mixed, chosen, write] of [
    [30,1,false,"cur",.25],[30,2,false,"tgt",.25],
    [330,3,false,"cur",.45],[330,4,false,"tgt",.45],
    [330,2,true,"cur",.35],[330,3,true,"tgt",.35],
  ]) {
    const d = migration(gap,turns,mixed);
    assert.equal(d.candidates[0].modelId,"tgt");
    assert.equal(d.modelId,chosen);
    assert.equal(d.stranded,chosen==="cur");
    close(d.candidates[0].switchCostUsd,write);
  }
  const d = migration(30,100,false,true);
  assert.equal(d.candidates[0].modelId,"tgt");
  assert.equal(d.modelId,"cur");
  assert.equal(d.backendId,"overflow");
  assert.equal(d.stranded,true);
  // Exact pair-level read/write rates independently, including an all-zero tier.
  const current = new PriceCard("cur",10,0).withPairTariff(new PairTariff("cur","a",0,0,3,2,2));
  const target = new PriceCard("tgt",1,0).withPairTariff(new PairTariff("tgt","b",0,0,1,5,9));
  close(breakEvenTurns(current,target),1);
  assert.equal(evaluateSwitch(current,target,50000,1).shouldSwitch,false);
  assert.equal(evaluateSwitch(current,target,50000,2).shouldSwitch,true);
});

test("operator-loaded v2 HTTP sidecar does not price legacy usage even on unlisted pairs", async () => {
  const dir = mkdtempSync(join(tmpdir(),"llmrouter-tariffs-test-"));
  const path = join(dir,"fleet.json"), tracePath = join(dir,"trace.jsonl");
  writeFileSync(path, JSON.stringify(fleet()));
  const sidecar = createDecideServer({fleetConfigPath:path, tracePath, traceRedact:true});
  await new Promise(resolve => sidecar.server.listen(0,"127.0.0.1",resolve));
  const url = "http://127.0.0.1:"+sidecar.server.address().port;
  try {
    for (const backend of [OVERRIDE,OTHER]) {
      const payload = {messages:[{role:"user",content:"xxxx"}],workload:"chat",session_id:backend,
        constraints:{allowed_pairs:[{model_id:LARGE,backend_id:backend}]}};
      const send = async (extra = {}) => {
        const result = await fetch(url+"/decide",{method:"POST",headers:{"content-type":"application/json"},
          body:JSON.stringify({...payload,...extra})});
        assert.equal(result.status,200);
        return result.json();
      };
      const d = await send();
      assert.equal(d.backend_id,backend);
      close(d.candidates[0].cost_usd, backend===OVERRIDE?.001:.012008);
      const f = await send({observed_usage:{input_tokens:1000,output_tokens:500,cache_read_tokens:100,cache_write_tokens:10}});
      assert.equal(f.backend_id,backend);
      assert.equal(f.reused_session,true);
    }
    const stats = await fetch(url+"/stats").then(r=>r.json());
    assert.equal(stats.cost_estimate.subtotal_usd,null);
    assert.equal(stats.cost_estimate.priced_rows,0);
    assert.equal(stats.cost_estimate.unpriced_rows,2);
    assert.equal(stats.cost_estimate.complete,false);
  } finally {
    await new Promise(resolve => sidecar.server.close(resolve));
    sidecar.trace?.close();
    try {
      const rows = readFileSync(tracePath,"utf8").trim().split("\n").map(JSON.parse).filter(row=>row.event==="usage");
      assert.equal(rows.length,2);
      assert.ok(rows.every(row=>row.cost_usd===null && row.cache_read_tokens===100 && row.backend_id===undefined));
    } finally {rmSync(dir,{recursive:true,force:true});}
  }
});
