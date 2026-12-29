import { test } from "node:test";
import assert from "node:assert/strict";
import {
  BackendRegistry, BackendSpec, CacheSemantics, PolicyEngine, PriceCard, PriceRegistry,
  RoutingRequest, SegmentKind, Message,
} from "../dist/index.js";
import { identityConfig } from "../dist/canonical_identity.js";

function engine() {
  const card = new PriceCard("text",4,12,new CacheSemantics(.1,1.25,2,64),
    200000,true,true,undefined,undefined,{chat:.8});
  return new PolicyEngine(new PriceRegistry(new Map([["text",card]])),
    new BackendRegistry([new BackendSpec("b",{models:["text"]})]));
}
function req(...messages) {
  return RoutingRequest.fromPayload({messages:messages.map(([role,content])=>({role,content})),
    workload:"chat",constraints:{allowed_models:["text"]}});
}
function close(a,b) { assert(Math.abs(a-b)<1e-10,a+" != "+b); }

test("nested result modalities are not priced as raw text repr",()=>{
  const e=engine();
  const media=[
    {type:"image",source:{type:"base64",data:"x".repeat(100000)}},
    {type:"input_audio",input_audio:{data:"a".repeat(100000)}},
    {type:"future_modality",payload:"z".repeat(100000)},
  ];
  const mixed=req(["user",[{type:"tool_result",content:[
    media[0],{type:"text",text:"x".repeat(40)},
    {type:"tool_result",content:[media[1],{type:"input_text",text:"😀".repeat(8)},media[2]]},
  ]}]]);
  const text=req(["user","x".repeat(40)+"\n"+"😀".repeat(8)]);
  assert.equal(e.estimateTotalTokens(mixed),12);
  assert.equal(e.estimateTotalTokens(text),12);
  assert.equal(e.estimatePrefixTokens(mixed),0);
  close(e.decide(mixed).candidates[0].costUsd,e.decide(text).candidates[0].costUsd);
  for(const content of [media.slice(0,2),media[0],[[media[0]],[media[1]]]]) {
    assert.equal(e.estimateTotalTokens(req(["user",[{type:"tool_result",content}]])),0);
  }
});

test("literal structured tool result stays textual JSON",()=>{
  const e=engine();
  for(const value of [
    {records:[{type:"order",value:"hello"}],n:7},
    [{value:"a"},{value:"b"}],["😀".repeat(8),"hello"],{result:[1,2]},
    [{type:"order",value:"hello"},{type:"invoice",value:"paid"}],
  ]) {
    const literal=JSON.stringify(value);
    const structured=req(["tool",[{type:"tool_result",content:value}]]);
    assert.equal(e.estimateTotalTokens(structured),Math.trunc([...literal].length/4));
  }
});

test("known tool call names and arguments are text input",()=>{
  const e=engine(),args={q:"a".repeat(10000)},rendered=JSON.stringify(args);
  const r=req(["assistant",[{type:"tool_use",name:"foo",input:args}]],
    ["user",[{type:"tool_result",content:"ok"}]]);
  const equivalent=req(["assistant","foo\n"+rendered],["user","ok"]);
  assert.equal(e.estimatePrefixTokens(r),2503);
  assert.equal(e.estimatePrefixTokens(equivalent),2503);
  assert.equal(e.estimateTotalTokens(r),2503);
  assert.equal(e.estimateTotalTokens(equivalent),2503);
  close(e.decide(r).candidates[0].costUsd,e.decide(equivalent).candidates[0].costUsd);
  const call=req(["assistant",[{type:"function",function:{name:"foo",arguments:rendered}}]],
    ["user",[{type:"function_call_output",output:"ok"}]]);
  assert.equal(e.estimateTotalTokens(call),e.estimateTotalTokens(r));
});

test("new trailing system content is full input, not reusable prefix",()=>{
  const e=engine(),r=req(["user","new!"],["system","a".repeat(8000)]);
  assert.equal(e.estimatePrefixTokens(r),0);
  assert.equal(e.estimateTotalTokens(r),2001);
  assert.equal(e.segmentTokens(r,e.estimatePrefixTokens(r)).size,0);
  const plain=req(["user","new!"+"a".repeat(8000)]);
  close(e.decide(r).candidates[0].costUsd,e.decide(plain).candidates[0].costUsd);
});

test("leading controls and old history reusable; tail controls are not",()=>{
  const e=engine(),r=req(["system","s".repeat(400)],["developer","d".repeat(400)],
    ["user","u".repeat(400)],["assistant","a".repeat(400)],["user","n".repeat(400)],
    ["system","new".repeat(266)+"xx"],["tool","t".repeat(400)],["developer","z".repeat(400)]);
  assert.equal(e.estimatePrefixTokens(r),400);
  assert.equal(e.estimateTotalTokens(r),900);
  assert.deepEqual(e.segmentTokens(r,e.estimatePrefixTokens(r)),
    new Map([[SegmentKind.System,200],[SegmentKind.History,200]]));
});

test("segment estimates do not include phantom control join tokens",()=>{
  const e=engine(),r=req(...Array.from({length:8},(_,i)=>[i%2?"system":"developer","x"]),["user","new!"]);
  const prefix=e.estimatePrefixTokens(r);
  assert.equal(prefix,2);
  assert.equal(e.estimateTotalTokens(r),3);
  assert.deepEqual(e.segmentTokens(r,prefix),new Map([[SegmentKind.System,2]]));
});

test("ordinary JSON projections and legacy/canonical digests stay unchanged", () => {
  const payload = {messages:[
    {role:"system",content:[{type:"text",text:"instruction"},{type:"tool_result",content:["a",null,[true,4],{x:1}]}]},
    {role:"user",content:[{type:"tool_result",content:["first",null,["inner",false,7],{x:2},[]]},
      {type:"image",source:{format:"synthetic"}},"plain"]},
  ]};
  const legacy = RoutingRequest.fromPayload(payload);
  assert.deepEqual(legacy.messages.map(m=>m.text), [
    "instruction\na,,true,4,[object Object]",
    "first,,inner,false,7,[object Object],\n[object Object]\nplain",
  ]);
  // Exact pre-fix golden Node legacy projection and digest values.
  assert.equal(legacy.stickyKey(),"ctx:e2d36af1d7b2e3e26564e9d3357df6a3");
  assert.equal(legacy.promptFingerprint(),"9660645f13a378fb580d40a4c411bef0");
  assert.equal(legacy.invalidatorsFingerprint(),"1bd6d3c700bfabb14bbfaebe75e3800d");
  const identity = identityConfig("canonical-v2","synthetic/projection");
  const canonical = RoutingRequest.fromPayload(payload,identity);
  assert.deepEqual(canonical.messages.map(m=>m.text),legacy.messages.map(m=>m.text));
  assert.equal(canonical.stickyKey(),"ctx2:2d45fa0994dd087ff5736112455e6b6a");
  assert.equal(canonical.promptFingerprint(),"pf2:b1bb9d6852922545fc87499ff2acc65f");
  assert.equal(canonical.invalidatorsFingerprint(),"iv2:9dadba044270eb65138f24332e1b423c");
});

test("reserved JSON data properties are not executable text conversions", () => {
  const literal = JSON.parse('{"toString":"display","valueOf":"raw","result":5}');
  assert.equal(new Message("user",[{type:"tool_result",content:literal}]).text,"[object Object]");
  assert.equal(new Message("user",[{type:"tool_result",content:[literal,null,["ok",{toString:0}]]}]).text,
    "[object Object],,ok,[object Object]");
  assert.equal(new Message("user",[{type:"text",text:{toString:null}},{type:"future",toString:false}]).text,
    "[object Object]\n[object Object]");
  // Legacy Message.text is a coarse projection; canonical keys must still
  // distinguish raw JSON data, not collapse differently shaped objects.
  const identity = identityConfig("canonical-v2","synthetic/projection");
  const canonical = RoutingRequest.fromPayload({messages:[
    {role:"user",content:[{type:"tool_result",content:literal}]},
  ]},identity);
  assert.equal(canonical.stickyKey(),"ctx2:93fcbaf833b3ba7868eadcc3889c9fdb");
  assert.notEqual(canonical.stickyKey(), RoutingRequest.fromPayload({messages:[
    {role:"user",content:[{type:"tool_result",content:{result:5}}]},
  ]},identity).stickyKey());

  // An SDK-only non-JSON object can carry executable coercion methods; the
  // legacy Message.text projection never needs to invoke them. We do not
  // claim that such objects are supported by the canonical encoder.
  let coercions = 0;
  const custom = {
    get toString() { coercions++; throw new Error("unexpected getter"); },
    valueOf() { coercions++; throw new Error("unexpected callback"); },
  };
  assert.equal(new Message("user",[{type:"tool_result",content:[custom]}]).text,"[object Object]");
  assert.equal(coercions,0);
});

test("direct Message.text retains array null slots, sibling aliases and cycle behavior", () => {
  const sibling = [1,null,true];
  const cyclic = ["first"]; cyclic.push(cyclic,null,sibling,sibling);
  assert.equal(new Message("user",[{type:"tool_result",content:cyclic}]).text,
    "first,,,1,,true,1,,true");
  let deep = {toString:null};
  for(let i=0;i<10000;i++) deep=[deep];
  assert.equal(new Message("user",[{type:"tool_result",content:deep}]).text,"[object Object]");
});

test("direct array text projection rejects malformed lengths before any index access", () => {
  assert.throws(()=>new Message("user",{length:0}).text,
    {name:"TypeError",message:"JSON text projection requires an array"});
  const invalid = [0.5,NaN,undefined,-1,Infinity,"3",{toString(){throw new Error("coerced length");}}];
  for (const length of invalid) {
    let reads = 0;
    const array = new Proxy([], {get(target,key,receiver){
      if (key === "length") return length;
      reads++;
      // A regressed synchronous walker cannot run away in this test.
      throw new Error("unexpected array access");
    }});
    assert.throws(()=>new Message("user",[{type:"tool_result",content:array}]).text,
      {name:"RangeError",message:"JSON text projection array length exceeds its safe bounds"});
    assert.equal(reads,0);
    assert.throws(()=>new Message("user",array).text,
      {name:"RangeError",message:"JSON text projection array length exceeds its safe bounds"});
    assert.equal(reads,0);
  }
});

test("direct sparse and shared array graphs consume one cumulative slot budget", () => {
  const maxSlots = 10*1024*1024;
  const sparse = [];
  sparse.length = 2**32-1;
  const oversized = new Proxy(sparse,{get(target,key,receiver){
    if (key === "length") return target.length;
    throw new Error("unexpected sparse index read");
  }});
  assert.throws(()=>new Message("user",[{type:"tool_result",content:oversized}]).text,
    {name:"RangeError",message:"JSON text projection array length exceeds its safe bounds"});

  let sharedReads = 0;
  const shared = new Proxy([1,2], {get(target,key,receiver){
    if (key !== "length") sharedReads++;
    return Reflect.get(target,key,receiver);
  }});
  let rootReads = 0;
  const graph = new Proxy([shared,shared], {get(target,key,receiver){
    if (key === "length") return maxSlots-4;
    if (++rootReads > 2) throw new Error("unexpected graph index read");
    return Reflect.get(target,key,receiver);
  }});
  // The outer content array reserves 1, the graph maxSlots-4, then each
  // occurrence of the shared two-slot child separately. Refuse the second
  // visit before touching its elements, even though the individual lengths fit.
  assert.throws(()=>new Message("user",[{type:"tool_result",content:graph}]).text,
    {name:"RangeError",message:"JSON text projection array length exceeds its safe bounds"});
  assert.equal(rootReads,2);
  assert.equal(sharedReads,2);
});

test("direct shared large strings consume one output budget across message blocks", () => {
  const part = "x".repeat(10*1024*1024);
  const shared = [part];
  const blocks = Array.from({length:10},()=>({type:"tool_result",content:shared}));
  let reads = 0;
  const graph = new Proxy(blocks,{get(target,key,receiver){
    if (key === "length") return target.length;
    // Guard the regression path before it can assemble an enormous output.
    if (++reads > 9) throw new Error("unexpected graph block read");
    return Reflect.get(target,key,receiver);
  }});
  assert.throws(()=>new Message("user",graph).text,
    {name:"RangeError",message:"JSON text projection exceeds its output limit"});
  assert.ok(reads>=8 && reads<=9);
  // Cross the internal chunk threshold without changing ordinary JSON text.
  const normal = Array.from({length:6000},(_,i)=>i%2===0 ? 1e20 : {label:i});
  assert.equal(new Message("user",[{type:"tool_result",content:normal}]).text,String(normal));
});
