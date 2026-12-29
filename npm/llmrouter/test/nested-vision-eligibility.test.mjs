/** Recognized nested image results narrow the ordinary decision pool only. */
import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {BackendRegistry, BackendSpec, CacheSemantics, PriceCard, PriceRegistry,
  PolicyEngine, RoutingRequest, identityConfig, WorkloadClass, WorkloadResolver, FEATURE_NAMES, PORTABLE_CHECKPOINT_FORMAT,
  extractFeatures, AffinityOutcomeCoordinator} from "../dist/index.js";

const cases=JSON.parse(readFileSync(new URL("../../../llmrouter/tests/fixtures/nested-vision-eligibility.json",import.meta.url),"utf8")).cases;
const ids=[identityConfig("legacy-v1"),identityConfig("canonical-v2","nested-vision-fixture")];
const TEXT={model_id:"text",backend_id:"t"},VISION={model_id:"vision",backend_id:"v"};
const PLAIN=cases[0],NESTED=cases.find(c=>c.id==="nested-image");
function engine(identity,resolver=undefined) {
  const prices=new PriceRegistry(new Map([
    ["text",new PriceCard("text",.1,.1,new CacheSemantics(),200000,true,false,undefined,undefined,{agent:.8})],
    ["vision",new PriceCard("vision",1,1,new CacheSemantics(),200000,true,true,undefined,undefined,{agent:.8})],
  ]));
  return new PolicyEngine(prices,new BackendRegistry([
    new BackendSpec("t",{models:["text"]}),new BackendSpec("v",{models:["vision"]}),
  ]),resolver,undefined,null,null,identity);
}
function request(identity,c,sid="stable",pairs=[TEXT,VISION],models) {
  return RoutingRequest.fromPayload({
    messages:[{role:"system",content:"s".repeat(8000)},{role:"user",content:"inspect synthetic data"},
      {role:"assistant",content:[{type:"tool_use",id:"tool-a",name:"read_image",input:c.tool_input??{}}]},
      {role:"user",content:c.content}],
    tools:[{name:"read_image",description:"fixture only",input_schema:{type:"object",properties:{}}}],
    workload:"agent",session_id:sid,constraints:{require_tools:true,...(pairs===null?{}:{allowed_pairs:pairs}),...(models?{allowed_models:models}:{})},
  },identity);
}
function checkDecision(d,c) {
  const selected=c.requires_vision?VISION:TEXT;
  assert.deepEqual([d.modelId,d.backendId],[selected.model_id,selected.backend_id]);
  const expected=(c.requires_vision?[VISION]:[TEXT,VISION]).map(p=>p.model_id+"@"+p.backend_id).sort();
  assert.deepEqual(d.candidates.map(v=>v.modelId+"@"+v.backendId).sort(),expected);
}
for(const identity of ids) for(const c of cases) {
  test(identity.scheme+": ordinary exact eligibility "+c.id,()=>{
    const e=engine(identity),plain=request(identity,PLAIN),req=request(identity,c);
    assert.equal(req.stickyKey(),plain.stickyKey());
    assert.equal(req.promptFingerprint(),plain.promptFingerprint());
    assert.equal(req.hasImages(),c.public_has_images);
    assert.equal(req.invalidatorsFingerprint()!==plain.invalidatorsFingerprint(),c.public_has_images);
    assert.equal(extractFeatures(req,WorkloadClass.Agent,PORTABLE_CHECKPOINT_FORMAT)[FEATURE_NAMES.indexOf("has_images")],Number(c.public_has_images));
    if(c.same_text_estimate) assert.equal(e.estimateTotalTokens(req),e.estimateTotalTokens(plain));
    checkDecision(e.decide(req,100),c);
    const strict=request(identity,c,"stable",[TEXT]);
    if(c.requires_vision) assert.throws(()=>e.decide(strict,100),/every candidate/);
    else assert.equal(e.decide(strict,100).backendId,"t");
  });
}
for(const c of cases) {
  test("canonical detached cold exact pair "+c.id,()=>{
    const id=ids[1],e=engine(id),sid="aff2:"+"b".repeat(64);
    checkDecision(e.decideDetached(request(id,c,sid),null,100),c);
    const strict=request(id,c,sid,[TEXT]);
    if(c.requires_vision) assert.throws(()=>e.decideDetached(strict,null,100),/every candidate/);
    else assert.equal(e.decideDetached(strict,null,100).backendId,"t");
    assert.equal(e.sessions.size,0);
  });
}
for(const id of ids) {
  test(id.scheme+": warm ordinary text pin cannot override nested image requirement",()=>{
    const e=engine(id),old=request(id,PLAIN),next=request(id,NESTED);
    e.recordDecision(old,e.decide(old,100),null,100);
    const s=e.sessions.peek(old.stickyKey());s.switchedAt=s.lastSeen;
    const d=e.decide(next,101);
    checkDecision(d,NESTED);
    assert(d.switched&&d.reusedSession&&!d.stranded);
    assert.deepEqual([s.pinnedModel,s.pinnedBackend],["text","t"]);
    assert.equal(s.invalidatorsHash,next.invalidatorsFingerprint());
    assert.equal(s.invalidatorsHash,old.invalidatorsFingerprint());
    e.recordDecision(next,d,null,101);
    assert.deepEqual([s.pinnedModel,s.pinnedBackend],["vision","v"]);
  });
}
for(const id of ids) {
  test(id.scheme+": omitted-pairs warm pin and model-only restriction",()=>{
    const e=engine(id),first=request(id,PLAIN,"stable",null),next=request(id,NESTED,"stable",null);
    e.recordDecision(first,e.decide(first,100),null,100);
    const d=e.decide(next,101);checkDecision(d,NESTED);
    assert(d.switched&&d.reusedSession);
    assert.throws(()=>e.decide(request(id,NESTED,"stable",null,["text"]),101),/every candidate/);
  });
}
test("legacy deep supported typed array remains iterative without a new depth limit",()=>{
  const e=engine(ids[0]);let child=NESTED.content[0].content;
  for(let i=0;i<256;i++)child=[child];
  const deep={content:[{type:"tool_result",content:child}],requires_vision:true};
  checkDecision(e.decide(request(ids[0],deep),100),deep);
});
test("actual authoritative warm text snapshot stays read-only but ineligible",()=>{
  const id=ids[1],e=engine(id),scope="trusted-scope",ref="a".repeat(64),clock={now:100};
  const c=new AffinityOutcomeCoordinator(scope,{clock:()=>clock.now}),template=request(id,PLAIN),decisions=[];
  const issue=(rid,row)=>c.issue(scope,{session_ref:ref,request_id:rid,
    prompt_fingerprint:template.promptFingerprint(),invalidators_hash:template.invalidatorsFingerprint(),
    select:ctx=>{
      const req=request(id,row,ctx.session_key.slice(4)),d=e.decideDetached(req,ctx.session,clock.now);
      decisions.push([d,ctx.session]);
      return {planned:{model_id:d.modelId,backend_id:d.backendId},
        authorized_pairs:d.candidates.map(v=>({model_id:v.modelId,backend_id:v.backendId})),
        workload:d.workload,source:d.workloadSource,confidence:d.workloadConfidence,prefix_tokens:e.estimatePrefixTokens(req)};
    },
  }).decision;
  const first=issue("first",PLAIN);
  c.record(scope,{request_id:"first",decision_id:first.decision_id,event_id:"e1",attempt_id:"a1",actual:TEXT,outcome:"succeeded"});
  const final=c.finalize(scope,{request_id:"first",decision_id:first.decision_id,final_event_id:"f1",outcome:"succeeded",served_attempt_id:"a1"});
  assert(final.turn_recorded);clock.now++;
  const old=c.snapshot(scope,ref),before=JSON.stringify(old),next=issue("second",NESTED),[d,snapshot]=decisions.at(-1);
  checkDecision(d,NESTED);
  assert(d.switched);assert.deepEqual(next.planned,VISION);
  assert.equal(JSON.stringify(old),before);assert.equal(JSON.stringify(snapshot),before);
  assert.equal(JSON.stringify(c.snapshot(scope,ref)),before);assert.equal(e.sessions.size,0);
});
test("structural cycle and scan budget fail closed before scoring",()=>{
  const id=ids[0],e=engine(id),cyclic=[];cyclic.push(cyclic);
  const c={content:[{type:"tool_result",content:cyclic}]};
  assert.throws(()=>e.decide(request(id,c,"cyclic",[TEXT]),100),/cyclic nested result capability/);
  for(const length of [10*1024*1024+1,.5,NaN,undefined,-1,Infinity,"4"]) {
    let reads=0;
    const malformed=new Proxy([], {get(target,key,receiver) {
      if(key==="length") return length;
      reads++;throw new Error("unexpected nested result access");
    }});
    assert.throws(()=>e.decide(request(id,{content:[{type:"tool_result",content:malformed}]},"malformed",[TEXT]),100),
      /nested result capability scan exceeds bounds/);
    assert.equal(reads,0);
  }
  assert.equal(e.decisionCount,0);assert.equal(e.sessions.size,0);
});


test("full scan after image and shared arrays count per occurrence",()=>{
  const id=ids[0],e=engine(id),image={type:"image",source:"synthetic"},cyclic=[];
  cyclic.push(cyclic);
  const row=values=>({content:[{type:"tool_result",content:values}],requires_vision:true});
  const estimate=e.estimatePrefixTokens;
  e.estimatePrefixTokens=()=>{throw new Error("estimator reached");};
  for(const values of [[image,cyclic],[image,{type:"tool_output",output:cyclic}]]) {
    assert.throws(()=>e.decide(request(id,row(values)),100),/cyclic nested result capability/);
  }
  // A direct-SDK array sentinel reserves most slots but rejects on its
  // second shared child, without allocating or traversing a huge sparse tail.
  const shared=[image,"x","y","z"];
  const bounded=new Proxy([shared,shared],{get(target,key,receiver){
    if(key==="length") return 10*1024*1024-2-shared.length;
    if(key==="2") throw new Error("unexpected sparse tail traversal");
    return Reflect.get(target,key,receiver);
  }});
  assert.throws(()=>e.decide(request(id,row(bounded)),100),/nested result capability scan exceeds bounds/);
  e.estimatePrefixTokens=estimate;
  const repeat=row([shared,shared,shared]);
  checkDecision(e.decide(request(id,repeat),100),repeat);
});

test("direct SDK iterator must agree with the bounded indexed array",()=>{
  const id=ids[0],e=engine(id),image={type:"image",source:"synthetic"};
  const row=values=>({content:[{type:"tool_result",content:values}],requires_vision:true});
  const estimate=e.estimatePrefixTokens;
  e.estimatePrefixTokens=()=>{throw new Error("estimator reached");};
  for(const mode of ["over","under","different"]) {
    const arr=[image];let reads=0;
    arr[Symbol.iterator]=function*(){
      if(mode==="under") return;
      reads++;yield mode==="different"?{type:"text",text:"different"}:image;
      if(mode==="over") {reads++;yield image;throw new Error("unexpected iterator advance");}
    };
    assert.throws(()=>e.decide(request(id,row(arr)),100),/nested result capability scan inconsistent iteration/);
    assert.equal(reads,mode==="over"?2:mode==="under"?0:1);
  }
  const block={type:"tool_result",content:[image]},outer=[block];let reads=0;
  outer[Symbol.iterator]=function*(){reads++;yield block;reads++;yield block;};
  assert.throws(()=>e.decide(request(id,{content:outer}),100),/nested result capability scan inconsistent iteration/);
  assert.equal(reads,2);
  e.estimatePrefixTokens=estimate;
  const stable=[image];stable[Symbol.iterator]=function*(){yield image;};
  checkDecision(e.decide(request(id,row(stable)),100),row(stable));
});

for(const id of ids) test(id.scheme+": custom resolver added image is rechecked before estimation",()=>{
  class AddingImage extends WorkloadResolver {
    resolve(req,...args){
      const result=super.resolve(req,...args);
      req.messages.at(-1).content[0].content.push({type:"image_url",image_url:{url:"synthetic"}});
      return result;
    }
  }
  const e=engine(id,new AddingImage()),plain=()=>({content:[{type:"tool_result",content:[{type:"text",text:"result"}]}]});
  const req=request(id,plain());assert(!req.hasImages());
  checkDecision(e.decide(req,100),{requires_vision:true});
  assert.throws(()=>e.decide(request(id,plain(),"stable",[TEXT]),100),/every candidate/);
});

test("custom resolver introduced cycle refuses before estimator",()=>{
  class AddingCycle extends WorkloadResolver {
    resolve(req,...args){
      const result=super.resolve(req,...args);
      const values=req.messages.at(-1).content[0].content;
      values.push(values);return result;
    }
  }
  const e=engine(ids[0],new AddingCycle());
  e.estimatePrefixTokens=()=>{throw new Error("estimator reached");};
  assert.throws(()=>e.decide(request(ids[0],{content:[{type:"tool_result",content:[{type:"image",source:"synthetic"}]}]}),100),
    /cyclic nested result capability/);
});
