import { test } from "node:test";
import assert from "node:assert/strict";
import {
  BackendRegistry, BackendSpec, CacheSemantics, PolicyEngine, PriceCard, PriceRegistry,
  RoutingRequest, SegmentKind,
} from "../dist/index.js";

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
