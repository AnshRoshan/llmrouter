/** Real file snapshots, restored ordinary HTTP feedback, and strict preflight. */
import assert from "node:assert/strict";
import test from "node:test";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {join} from "node:path";
import {tmpdir} from "node:os";
import {
  buildEngine, createDecideServer, identityConfig, RoutingRequest, saveSnapshotFile,
  loadSnapshotFile, takeSnapshot, restoreSnapshot,
} from "../dist/index.js";

const fixture = JSON.parse(readFileSync(new URL(
  "../../../llmrouter/tests/fixtures/session-snapshot-deadlines.json",import.meta.url),"utf8"));
const first = fixture.request.messages[0];
const payload = {...fixture.request,messages:[
  {role:first.role,content:first.content.repeat(first.repeat)},...fixture.request.messages.slice(1)
]};
const schemes = [identityConfig(),identityConfig("canonical-v2","synthetic-session-deadline")];

function installedClock() {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis.performance,"now");
  const originalDate = Date.now;
  let mono = 1000, wall = 1_000_000;
  Object.defineProperty(globalThis.performance,"now",{value:()=>mono*1000,configurable:true});
  Date.now=()=>wall*1000;
  return {
    set(t,w=1_000_000) {mono=t;wall=w;},
    close() {
      if(descriptor)Object.defineProperty(globalThis.performance,"now",descriptor);
      else delete globalThis.performance.now;
      Date.now=originalDate;
    },
  };
}
const engine = identity=>buildEngine(null,undefined,null,identity);
const request = (identity,sid="synthetic-deadline")=>RoutingRequest.fromPayload(
  {...payload,session_id:sid},identity);
const fields = s=>[s.turnsSeen,s.expiresAt,s.lastSeen,s.observedCacheHitRate,...s.ewma];
function seeded(identity,clock,sid="synthetic-deadline",tick=1000) {
  const source=engine(identity),req=request(identity,sid);
  clock.set(tick);
  for(let i=0;i<2;i++)source.recordDecision(req,source.decide(req,tick),{cacheReadTokens:20,cacheWriteTokens:80},tick);
  const old=source.sessions.peek(req.stickyKey());
  assert.equal(old.turnsSeen,2);assert.equal(old.expiresAt,tick+3600);
  assert.ok(Math.abs(old.observedCacheHitRate-.2)<1e-12);
  return {source,req,old};
}
const row=(snap,req)=>snap.sessions[req.stickyKey()];

for(const identity of schemes) {
  for(const c of fixture.cases)test(`${identity.scheme}: session deadline ${c.id}`,async()=>{
    const clock=installedClock(),folder=mkdtempSync(join(tmpdir(),"session-deadline-"));
    let sidecar;
    try {
      const {source,req,old}=seeded(identity,clock);
      if(c.unset)old.expiresAt=0;
      const path=join(folder,"source.json"),tracePath=join(folder,"trace.jsonl");
      clock.set(c.saved);
      saveSnapshotFile(path,source);
      const raw=readFileSync(path),snapshot=JSON.parse(raw);
      const saved=row(snapshot,req);
      assert.equal(saved.expires_in,c.age);
      assert.equal(Object.hasOwn(saved,"expires_at_set"),c.marker);
      if(c.marker)assert.equal(saved.expires_at_set,true);
      const target=engine(identity);
      clock.set(c.restored,1_007_200);
      assert.equal(loadSnapshotFile(path,target),true);
      const restored=target.sessions.peek(req.stickyKey());
      assert.equal(restored.expiresAt,c.deadline);
      assert.equal(restored.turnsSeen,old.turnsSeen);
      assert.deepEqual(restored.ewma,old.ewma);
      const before=fields(restored);
      if(!c.unset && c.age>0)assert.ok(row(takeSnapshot(target),req).expires_in>0);
      clock.set(c.feedback,1_007_200);
      sidecar=createDecideServer({engine:target, token:"synthetic-only",tracePath,traceRedact:true});
      await new Promise(resolve=>sidecar.server.listen(0,"127.0.0.1",resolve));
      const base="http://127.0.0.1:"+sidecar.server.address().port;
      const headers={"content-type":"application/json",authorization:"Bearer synthetic-only"};
      const response=await fetch(base+"/decide",{method:"POST",headers,
        body:JSON.stringify({...payload,observed_usage:fixture.feedback})});
      assert.equal(response.status,200);
      const decision=await response.json();
      assert.deepEqual([decision.model_id,decision.backend_id],["gpt-mini-class","openai"]);
      assert.equal(decision.reused_session,c.live);
      const estimate=(await fetch(base+"/stats",{headers}).then(r=>r.json())).cost_estimate;
      assert.equal(estimate.usage_rows,1);
      assert.equal(estimate.priced_rows,Number(c.live));
      assert.equal(estimate.unpriced_rows,Number(!c.live));
      const session=target.sessions.peek(req.stickyKey());
      if(c.live) {
        assert.ok(Math.abs(estimate.subtotal_usd-.0002325)<1e-12);
        assert.equal(session,restored);
        assert.equal(session.turnsSeen,3);
        assert.ok(session.ewma[1]>before[5]);
      } else {
        assert.equal(estimate.subtotal_usd,null);
        assert.notEqual(session,restored);
        assert.equal(session.turnsSeen,1);
        assert.deepEqual(session.ewma,[0,0]);
        assert.equal(session.observedCacheHitRate,null);
        assert.deepEqual(fields(restored),before);
      }
      sidecar.trace?.close();
      const events=readFileSync(tracePath,"utf8").trim().split("\n").map(JSON.parse);
      const usage=events.filter(e=>e.event==="usage");
      assert.equal(usage.length,Number(c.live));
      if(c.live) {
        assert.ok(Math.abs(usage[0].cost_usd-.0002325)<1e-12);
        assert.equal(usage[0].cache_read_tokens,900);
      }
      assert.equal(events.filter(e=>e.event==="decision").length,1);
      assert.deepEqual(readFileSync(path),raw);
    } finally {
      sidecar?.trace?.close();
      if(sidecar?.server.listening)await new Promise(resolve=>sidecar.server.close(resolve));
      clock.close();rmSync(folder,{recursive:true,force:true});
    }
  });

  for(const c of fixture.refused)test(`${identity.scheme}: impossible restored clock ${c.id}`,()=>{
    const clock=installedClock(),folder=mkdtempSync(join(tmpdir(),"session-deadline-bad-clock-"));
    try {
      const {source,req}=seeded(identity,clock);
      const path=join(folder,"source.json");
      clock.set(c.saved);
      saveSnapshotFile(path,source);
      const raw=readFileSync(path);
      assert.equal(Object.hasOwn(row(JSON.parse(raw),req),"expires_at_set"),c.marker);
      const {source:target}=seeded(identity,clock,"target-existing",20);
      const before=takeSnapshot(target);
      clock.set(c.restored);
      assert.throws(()=>loadSnapshotFile(path,target),/session deadline|due session/);
      clock.set(20);
      assert.deepEqual(takeSnapshot(target),before);
      assert.deepEqual(readFileSync(path),raw);
    } finally {clock.close();rmSync(folder,{recursive:true,force:true});}
  });

  for(const form of ["zero","missing","null"])test(`${identity.scheme}: legacy unmarked ${form}`,()=>{
    const clock=installedClock();
    try {
      const {source,req}=seeded(identity,clock);
      clock.set(4600);
      const snap=takeSnapshot(source),saved=row(snap,req);
      assert.equal(saved.expires_at_set,true);
      delete saved.expires_at_set;
      if(form==="missing")delete saved.expires_in;
      if(form==="null")saved.expires_in=null;
      const target=engine(identity);
      clock.set(0);
      restoreSnapshot(target,snap);
      const restored=target.sessions.peek(req.stickyKey());
      assert.equal(restored.expiresAt,0);
      assert.equal(target.sessions.touch(req.stickyKey(),5000),restored);
    } finally {clock.close();}
  });

  const bad=[
    {expires_in:"0"},{expires_in:true},{expires_in:[]},{expires_in:NaN},{expires_in:Infinity},
    {expires_in:-Number.MAX_VALUE,_large_clock:true},
    {expires_in:0,expires_at_set:false},{expires_in:0,expires_at_set:1},
    {expires_in:0,expires_at_set:"true"},{expires_in:null,expires_at_set:true},
    {expires_in:-1,expires_at_set:true},{expires_in:1,expires_at_set:true},
    {expires_at_set:true,_missing_age:true},
  ];
  for(const [i,invalid] of bad.entries())test(`${identity.scheme}: preflight invalid session deadline ${i}`,()=>{
    const clock=installedClock();
    try {
      const {source,req:a}=seeded(identity,clock,"source-a");
      const b=request(identity,"source-b");
      source.recordDecision(b,source.decide(b,1000),undefined,1000);
      source.backends.health("openai").recordSuccess(50,1000);
      const snap=takeSnapshot(source),saved=row(snap,b);
      assert.deepEqual(Object.keys(snap.sessions),[a.stickyKey(),b.stickyKey()]);
      for(const [k,v] of Object.entries(invalid))if(!k.startsWith("_"))saved[k]=v;
      if(invalid._missing_age)delete saved.expires_in;
      const {source:target}=seeded(identity,clock,"target-existing",20);
      const before=takeSnapshot(target);
      clock.set(invalid._large_clock ? 1e305 : 20);
      assert.throws(()=>restoreSnapshot(target,snap),/session deadline/);
      clock.set(20);
      assert.deepEqual(takeSnapshot(target),before);
    } finally {clock.close();}
  });

  test(`${identity.scheme}: invalid file marker preserves state and bytes`,()=>{
    const clock=installedClock(),folder=mkdtempSync(join(tmpdir(),"session-deadline-invalid-"));
    try {
      const {source,req}=seeded(identity,clock);
      clock.set(4600);
      const snap=takeSnapshot(source);
      row(snap,req).expires_at_set=false;
      const path=join(folder,"invalid.json");
      writeFileSync(path,JSON.stringify(snap));
      const raw=readFileSync(path);
      const {source:target}=seeded(identity,clock,"target-existing",20);
      const before=takeSnapshot(target);
      assert.throws(()=>loadSnapshotFile(path,target),/session deadline/);
      assert.deepEqual(takeSnapshot(target),before);
      assert.deepEqual(readFileSync(path),raw);
    } finally {clock.close();rmSync(folder,{recursive:true,force:true});}
  });
}
