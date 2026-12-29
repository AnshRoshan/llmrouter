/** Offline #128 acceptance fixture only; no gateway, executor or rollout API. */
import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { readFileSync } from "node:fs";
import { canonicalEncode, identityConfig, parseFleet, PolicyEngine, WorkloadResolver,
         RoutingRequest, takeSnapshot } from "../dist/index.js";

const F = JSON.parse(readFileSync(new URL("../../../llmrouter/tests/fixtures/shadow-rollout-v1.json", import.meta.url), "utf8"));
const KEY = Buffer.from(F.key_hex, "hex"), MODEL = F.model_id;
const mac = (domain, values) => createHmac("sha256", KEY).update(domain + "\0").update(canonicalEncode(values)).digest();
const cohort = (tenant, session, epoch=F.epoch) => mac("llmrouter-rollout-v1", [epoch,tenant,session]).readBigUInt64BE();
const sampled = (tenant, session, bps) => session !== null && cohort(tenant,session) < ((1n<<64n)*BigInt(bps))/10000n;
// JSON tuple keys avoid backend-only/name-separator collisions.
const pairKey = pair => JSON.stringify(pair);
const contains = (pool, pair) => pool.some(p => pairKey(p) === pairKey(pair));
function fixtureChoice({tenant,session,bps,mode,killed,registered,grant,native,preview}) {
  const eligible = registered.filter(p => contains(grant,p));
  if (!contains(eligible,native)) return [null,null];
  if (killed || mode === "native" || !sampled(tenant,session,bps)) return [native,null];
  let recommendation;
  try { recommendation = preview(eligible); }
  catch (e) { if (e instanceof RangeError || e instanceof TypeError) return [native,null]; throw e; }
  if (!contains(eligible,recommendation)) return [native,null];
  return [mode === "canary" ? recommendation : native,recommendation];
}
function req(identity,tenant,session,allowed,turn) {
  const sid = "aff2:"+mac("fixture-preview-v1",[tenant,session]).toString("hex");
  return RoutingRequest.fromPayload({
    messages:[{role:"system",content:"invented control"},{role:"user",content:turn}],
    session_id:sid,workload:"chat",constraints:{allowed_pairs:[...allowed].sort((a,b)=>pairKey(a).localeCompare(pairKey(b))).map(([model_id,backend_id])=>({model_id,backend_id}))}
  },identity);
}
function state(engine) {
  return structuredClone([takeSnapshot(engine), [...engine.backends.allHealth()].map(h=>({...h})),engine.decisionCount]);
}

test("synthetic cohort vectors preserve groups and monotonic percentage expansion",()=>{
  for(const [tenant,session,expected] of F.vectors) {
    assert.equal(cohort(tenant,session).toString(16).padStart(16,"0"),expected);
    const chosen=Array.from({length:101},(_,i)=>sampled(tenant,session,i*100));
    assert.deepEqual(chosen,[...chosen].sort());assert.equal(chosen[0],false);assert.equal(chosen[100],true);
  }
  assert(!sampled("tenant-a","shared-session",2932));assert(sampled("tenant-a","shared-session",2933));
  assert(!sampled("tenant-b","shared-session",9304));assert(sampled("tenant-b","shared-session",9305));
  assert(!sampled("tenant-a",null,10000));
  assert.notEqual(cohort("tenant-a","shared-session","synthetic-v2"),cohort("tenant-a","shared-session"));
});

test("two isolated scopes preserve native proposal, canary membership and full SDK state on rollback",()=>{
  const oldPerf=Object.getOwnPropertyDescriptor(globalThis,"performance"),oldDate=Date.now;
  Object.defineProperty(globalThis,"performance",{value:{now:()=>100000},configurable:true});
  Date.now=()=>1000000000;
  try {
    const registered=F.fleet.backends.flatMap(b=>b.models.map(m=>[m,b.backend_id]));
    for(const suffix of ["a","b"]){
      const tenant="tenant-"+suffix;
      const native=[MODEL,suffix+"-native"],other=[MODEL,suffix+"-candidate"];
      const grant=[native,other,[MODEL,"not-registered"]];
      const identity=identityConfig("canonical-v2","synthetic-pool-"+suffix);
      const {prices,backends}=parseFleet(F.fleet);
      const e=new PolicyEngine(prices,backends,new WorkloadResolver(),undefined,undefined,undefined,identity);
      const seed=req(identity,tenant,"seed-session",[native],"synthetic seed");
      e.recordDecision(seed,e.decide(seed,100),undefined,100);
      e.backends.health(other[1]).recordSuccess(20,100);
      const before=state(e),calls=[];
      const preview=(allowed,turn="first")=>{
        calls.push(allowed.map(pairKey).sort());
        const d=e.decideDetached(req(identity,tenant,"shared-session",allowed,turn),null,100);
        assert(d.candidates.every(c=>c.modelId===MODEL));
        assert.deepEqual(d.candidates.map(c=>pairKey([c.modelId,c.backendId])).sort(),[native,other].map(pairKey).sort());
        assert.equal(d.reusedSession,false);
        assert.equal(d.modelId,MODEL);
        return [d.modelId,d.backendId];
      };
      const plan=(overrides={})=>fixtureChoice({tenant,session:"shared-session",bps:10000,mode:"shadow",
                                                 killed:false,registered,grant,native,preview,...overrides});
      assert.deepEqual(plan(),[native,other]);
      assert.deepEqual(plan({preview:allowed=>preview(allowed,"different turn")}),[native,other]);
      assert.deepEqual(plan({mode:"canary",bps:5000}),suffix==="a"?[other,other]:[native,null]);
      assert.deepEqual(plan({mode:"canary"}),[other,other]);
      const count=calls.length;
      assert.deepEqual(plan({mode:"canary",killed:true}),[native,null]);
      assert.deepEqual(plan({mode:"native"}),[native,null]);
      assert.deepEqual(plan({session:null}),[native,null]);
      assert.deepEqual(plan({grant:[]}),[null,null]);
      // Nonempty eligible grant still cannot authorize the native intent.
      assert.deepEqual(plan({grant:[other]}),[null,null]);
      assert.deepEqual(plan({mode:"canary",killed:true,grant:[other]}),[null,null]);
      assert.equal(calls.length,count);
      assert.deepEqual(plan({mode:"canary",preview:()=>{throw new RangeError("invented timeout");}}),[native,null]);
      assert.deepEqual(plan({mode:"canary",preview:()=>[MODEL,(suffix==="a"?"b":"a")+"-candidate"]}),[native,null]);
      assert.deepEqual(plan({mode:"canary",preview:()=>["synthetic-foreign",native[1]]}),[native,null]);
      assert(calls.every(scope=>JSON.stringify(scope)===JSON.stringify([native,other].map(pairKey).sort())));
      assert.deepEqual(state(e),before);
    }
  } finally {
    Date.now=oldDate;Object.defineProperty(globalThis,"performance",oldPerf);
  }
});
