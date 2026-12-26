import test from "node:test";
import assert from "node:assert/strict";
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
