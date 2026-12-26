import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  BackendRegistry, BackendSpec, CacheSemantics, PolicyEngine, PriceCard, PriceRegistry,
  RoutingRequest, SessionPolicy, WorkloadClass, WorkloadSource, SegmentKind,
  breakEvenTurns, evaluateSwitch, prefixCost, buildEngine,
} from "../dist/index.js";

const close = (a,b) => assert.ok(Math.abs(a-b) < 1e-10, a + " != " + b);
function card(id, price, read, write = 1.25, {minimum=1024, quality=.8, offPeak=1, windows=[]}={}) {
  return new PriceCard(id, price, 1, new CacheSemantics(read, write, 2, minimum),
    200000, true, false, undefined, undefined, {chat: quality}, 800, 1, 1, offPeak, windows);
}
function request(allowed = [], turns=100) {
  return RoutingRequest.fromPayload({
    messages: [{role: "system", content: "s".repeat(4200)}, {role: "user", content: "hi"}],
    workload: "chat", session_id: "s", expected_gap_s: 330, expected_turns: turns,
    constraints: {allowed_models: allowed},
  });
}
function engineWith(...cards) {
  return new PolicyEngine(new PriceRegistry(new Map(cards.map(c => [c.modelId,c]))),
    new BackendRegistry(cards.map(c => new BackendSpec(c.modelId+"-backend",{models:[c.modelId]}))));
}
function pin(engine, req, model, backend, now=100) {
  engine.sessions.put(new SessionPolicy(req.stickyKey(),WorkloadClass.Chat,WorkloadSource.ExplicitTag,
    1,model,backend,now), now);
}

test("equal discount R* preserved; inclusive horizon has 5/6 boundary", () => {
  const cur=card("cur",3,.1), tgt=card("tgt",1,.1);
  close(breakEvenTurns(cur,tgt),4.75);
  for(const n of [5,6]) {
    const keep=(50000/1e6)*n*.3, move=prefixCost(tgt,50000,n);
    const v=evaluateSwitch(cur,tgt,50000,n);
    assert.equal(v.shouldSwitch, move<=keep);
    assert.equal(v.shouldSwitch, n===6);
    close(v.oneTimeCostUsd,.05*(1.25-.3));
    close(v.perTurnSavingUsd,.05*(.3-.1));
  }
});

test("different model read multipliers match direct sum boundaries", () => {
  const cur=card("cur",3,.1), tgt=card("legacy",.5,.5,1);
  close(breakEvenTurns(cur,tgt),4);
  for(const [n,want] of [[2,false],[4,false],[5,true],[6,true]]) {
    const stay=n*.015, move=prefixCost(tgt,50000,n);
    assert.equal(evaluateSwitch(cur,tgt,50000,n).shouldSwitch,want);
    assert.equal(move<=stay+1e-12,want);
  }
  const cheap=card("cheap",2,1,1), warm=card("warm",4,.1);
  assert.equal(breakEvenTurns(warm,cheap),Infinity);
  assert.equal(evaluateSwitch(warm,cheap,50000,100).shouldSwitch,false);
  assert.equal(evaluateSwitch(cheap,warm,50000,3).shouldSwitch,true);
});

test("minimum cache floor, current cold and timestamped pricing", () => {
  const cur=card("cur",3,.1), tgt=card("tgt",1,.1,1.25,{minimum:4096});
  close(prefixCost(tgt,2000,3),.006);
  assert.equal(breakEvenTurns(cur,tgt,2000),Infinity);
  assert.equal(evaluateSwitch(cur,tgt,2000,100).shouldSwitch,false);
  const ready=card("ready",1,.1);
  assert.equal(evaluateSwitch(cur,ready,50000,1).shouldSwitch,false);
  assert.equal(evaluateSwitch(cur,ready,50000,1,false,null,true).shouldSwitch,true);
  assert.equal(evaluateSwitch(cur,ready,50000,100,true).shouldSwitch,false);
  const off=card("off",4,.1,1.25,{offPeak:.25,windows:[[60,120]]});
  const target=card("target",2,.1);
  const stamp=new Date("2026-12-22T03:00:00Z");
  assert.notEqual(breakEvenTurns(off,target),Infinity);
  assert.equal(breakEvenTurns(off,target,null,stamp),Infinity);
  assert.equal(evaluateSwitch(off,target,50000,100,false,stamp).shouldSwitch,false);
  close(prefixCost(off,50000,2,"5m",stamp),.0675);
});

test("policy passes decision timestamp to migration economics", () => {
  const off=card("off",4,.1,1.25,{quality:.1,offPeak:.25,windows:[[60,120]]});
  const target=card("target",2,.1,1.25,{quality:.99});
  const r=request();
  const listed=engineWith(off,target);
  pin(listed,r,"off","off-backend");
  assert.equal(listed.decide(r,101).modelId,"target");
  const discounted=engineWith(off,target);
  pin(discounted,r,"off","off-backend");
  const choice=discounted.decide(r,101,new Date("2026-12-22T03:00:00Z"));
  assert.equal(choice.candidates[0].modelId,"target");
  assert.equal(choice.modelId,"off");
});

test("sticky TTL from selected Sonnet rather than ranked GPT", () => {
  const e=buildEngine();
  const first=request(["claude-sonnet-class"]);
  const d1=e.decide(first,100);
  e.recordDecision(first,d1,undefined,100);
  const d2=e.decide(request(),101);
  assert.equal(d2.modelId,"claude-sonnet-class");
  assert.notEqual(d2.candidates[0].modelId,d2.modelId);
  assert.equal(d2.ttlBySegment.get(SegmentKind.System),"1h");
});

test("forced fallback to model with no TTL tiers yields no TTL recommendation", () => {
  const cur=new PriceCard("mixed",3,1,new CacheSemantics(.1,1.25,2,1024,["5m","1h"],true,true));
  const tgt=new PriceCard("no-tier",1,1,new CacheSemantics(1,1,1,512,[],false,false,0));
  const e=engineWith(cur,tgt), r=request();
  pin(e,r,"mixed","mixed-backend");
  for(let i=0;i<5;i++) e.backends.health("mixed-backend").recordFailure("outage",null,100);
  const d=e.decide(r,100.1);
  assert.equal(d.modelId,"no-tier");
  assert.equal(d.switched,true);
  assert.equal(d.ttlBySegment.size,0);
});

function weightedCards() {
  const sem = new CacheSemantics(.1, 1.25, 2, 1024, ["5m", "1h"], true, true);
  return [
    new PriceCard("cur", 3, 1, sem, 300000, true, false, undefined, undefined, {chat: .01}),
    new PriceCard("tgt", 1, 1, sem, 300000, true, false, undefined, undefined, {chat: .99}),
  ];
}

test("mixed and 1h migration pricing agrees with independent direct cost sums", () => {
  const [cur, tgt] = weightedCards();
  for (const [long, cold, firstAllowed] of [[0,.0625,6], [25000,.08125,8], [50000,.1,10]]) {
    for (let n=1; n<13; n++) {
      const stay=n*.015, move=cold+(n-1)*.005;
      const price={tgtWrite1hTokens:long};
      const v=evaluateSwitch(cur,tgt,50000,n,false,null,false,price);
      close(prefixCost(tgt,50000,n,"5m",null,long),move);
      close(v.oneTimeCostUsd,cold-.015);
      close(v.perTurnSavingUsd,.01);
      assert.equal(v.shouldSwitch,n>=firstAllowed);
      assert.equal(v.shouldSwitch,move<=stay+1e-12);
      close(v.breakEvenTurns,breakEvenTurns(cur,tgt,50000,null,false,price));
    }
  }
  close(prefixCost(tgt,50000,6),.0875);
  close(prefixCost(tgt,50000,6,"5m",null,50000),.125);
});

test("pair factors, cold stay tier, cache minimum and invalid parameters", () => {
  const [cur,tgt]=weightedCards();
  const v=evaluateSwitch(cur,tgt,50000,100,false,null,false,{curCostFactor:.5,tgtCostFactor:2});
  assert.equal(v.shouldSwitch,false);
  assert.equal(v.breakEvenTurns,Infinity);
  for(let n=1;n<10;n++) {
    const keep=.15*(2+(n-1)*.1)*.5, move=.05*(1.25+(n-1)*.1)*1.25;
    const verdict=evaluateSwitch(cur,tgt,50000,n,false,null,true,
      {curWrite1hTokens:50000,curCostFactor:.5,tgtCostFactor:1.25});
    assert.equal(verdict.shouldSwitch,move<=keep+1e-12);
  }
  assert.equal(evaluateSwitch(cur,tgt,50000,1,false,null,true,
    {curCostFactor:.35,tgtWrite1hTokens:50000}).shouldSwitch,false);
  assert.equal(evaluateSwitch(cur,tgt,50000,1,false,null,true,
    {curCostFactor:.35,curWrite1hTokens:50000,tgtWrite1hTokens:50000}).shouldSwitch,true);
  close(prefixCost(tgt,500,3,"5m",null,500,2),.003);
  assert.equal(evaluateSwitch(cur,tgt,50000,100,true,null,false,{tgtCostFactor:0}).shouldSwitch,false);
  for(const bad of [-1,50001]) {
    assert.throws(()=>evaluateSwitch(cur,tgt,50000,6,false,null,false,{tgtWrite1hTokens:bad}));
  }
  for(const bad of [-1,NaN,Infinity]) {
    assert.throws(()=>evaluateSwitch(cur,tgt,50000,6,false,null,false,{tgtCostFactor:bad}));
  }
});

function weightedRequest(gap,turns,mixed=false,allowedPairs) {
  const messages=[{role:"system",content:"s".repeat(mixed?100000:200000)}];
  if(mixed) messages.push({role:"assistant",content:"a".repeat(100000)});
  messages.push({role:"user",content:"hi"});
  return RoutingRequest.fromPayload({messages,workload:"chat",session_id:"s",
    expected_gap_s:gap,expected_turns:turns,
    constraints:allowedPairs?{allowed_pairs:allowedPairs}:{}});
}
function weightedDecision(r,backends,failPin=false) {
  const [cur,tgt]=weightedCards();
  const e=new PolicyEngine(new PriceRegistry(new Map([[cur.modelId,cur],[tgt.modelId,tgt]])),
    new BackendRegistry(backends));
  if(failPin) e.backends.health("cur-backend").rateLimitedUntil=1000;
  // Seed a synthetic pin with zero recorded turns, so the explicit
  // inclusive horizon is exactly expected_turns.
  pin(e,r,"cur","cur-backend",100);
  return e.decide(r,101);
}
test("routing uses recommended target TTL in guard and ranking penalty", () => {
  const backends=[new BackendSpec("cur-backend",{models:["cur"]}),
    new BackendSpec("tgt-backend",{models:["tgt"]})];
  for(const [gap,n,mixed,want,write] of [[30,6,false,"tgt",.0625],
    [330,6,false,"cur",.1],[330,10,false,"tgt",.1],
    [330,6,true,"cur",.08125],[330,8,true,"tgt",.08125]]) {
    const d=weightedDecision(weightedRequest(gap,n,mixed),backends);
    assert.equal(d.candidates[0].modelId,"tgt");
    assert.equal(d.modelId,want);
    assert.equal(d.stranded,want==="cur");
    close(d.candidates[0].switchCostUsd,write);
    assert.equal(d.ttlBySegment.get(SegmentKind.System),gap===30?"5m":"1h");
    if(mixed) assert.equal(d.ttlBySegment.get(SegmentKind.History),"5m");
  }
});

test("routing compares viable overflow factor and bypasses guard on forced failover", () => {
  const r=weightedRequest(30,100);
  let d=weightedDecision(r,[new BackendSpec("cur-backend",{models:["cur"],costFactor:.5}),
    new BackendSpec("tgt-backend",{models:["tgt"],costFactor:2})]);
  assert.equal(d.candidates[0].modelId,"tgt");
  assert.equal(d.modelId,"cur");
  close(d.candidates[0].switchCostUsd,.125);
  const backends=[new BackendSpec("cur-backend",{models:["cur"],costFactor:2}),
    new BackendSpec("cur-alt",{models:["cur"],costFactor:.1}),
    new BackendSpec("tgt-backend",{models:["tgt"],costFactor:1})];
  d=weightedDecision(r,backends,true);
  assert.equal(d.candidates[0].modelId,"tgt");
  assert.equal(d.modelId,"cur");
  assert.equal(d.backendId,"cur-alt");
  assert.equal(d.stranded,true);
  d=weightedDecision(weightedRequest(330,1,false,[{model_id:"tgt",backend_id:"tgt-backend"}]),backends);
  assert.equal(d.modelId,"tgt");
  assert.equal(d.backendId,"tgt-backend");
  assert.equal(d.switched,true);
  assert.equal(d.stranded,false);
  assert.equal(d.ttlBySegment.get(SegmentKind.System),"1h");
});


const economicsOracle = JSON.parse(readFileSync(new URL(
  "../../../llmrouter/tests/fixtures/cache-economics.json", import.meta.url), "utf8"));
function oracleCard(name) {
  const spec = economicsOracle.cards[name];
  return new PriceCard(name, spec.input_per_mtok, 1, new CacheSemantics(
    spec.read_mult, spec.write_mult_5m, spec.write_mult_1h, spec.minimum,
    ["5m", "1h"], true, true), 200000, true, false, undefined, undefined,
    {}, 800, 1, 1, spec.off_peak_input_mult ?? 1, spec.peak_windows_utc ?? []);
}
for (const row of economicsOracle.cases) test("integer microdollar oracle: " + row.name, () => {
  const cur = oracleCard(row.cur), tgt = oracleCard(row.tgt);
  const stamp = row.at_utc === null ? null : new Date(row.at_utc);
  const price = {curWrite1hTokens: row.cur_write_1h_tokens, tgtWrite1hTokens: row.tgt_write_1h_tokens,
    curCostFactor: row.cur_factor, tgtCostFactor: row.tgt_factor};
  const expected = row.expected;
  const [cr, cw, tr, tw] = expected.rates_micro_usd;
  const fraction = expected.following_reads;
  const rStar = fraction === "infinity" ? Infinity : fraction[0] / fraction[1];
  const assertReadCount = (actual) => rStar === Infinity ? assert.equal(actual, Infinity) : close(actual, rStar);
  for (const [turns, shouldSwitch] of expected.horizons) {
    for (const [model, read, write, longTokens, factor] of [
      [cur, cr, cw, row.cur_write_1h_tokens, row.cur_factor],
      [tgt, tr, tw, row.tgt_write_1h_tokens, row.tgt_factor],
    ]) {
      // Sum the hand-derived integer charges, not the runtime's rates.
      const total = turns <= 0 ? 0 : write + (turns - 1) * read;
      close(prefixCost(model, row.prefix_tokens, turns, "5m", stamp, longTokens, factor), total / 1e6);
    }
    const verdict = evaluateSwitch(cur, tgt, row.prefix_tokens, turns, false, stamp, row.current_cold, price);
    assertReadCount(breakEvenTurns(cur, tgt, row.prefix_tokens, stamp, row.current_cold, price));
    assertReadCount(verdict.breakEvenTurns);
    assert.equal(verdict.turnsRemaining, turns);
    assert.equal(verdict.shouldSwitch, shouldSwitch, `inclusive requests: ${turns}`);
    const extra = cr > tr ? tw - (row.current_cold ? cw : cr) : 0;
    const saving = cr > tr ? cr - tr : 0;
    close(verdict.oneTimeCostUsd, extra / 1e6);
    close(verdict.perTurnSavingUsd, saving / 1e6);
  }
});
