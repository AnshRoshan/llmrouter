import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { identityConfig } from "../dist/canonical_identity.js";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { RoutingRequest, rendezvousPick, rendezvousRank, buildEngine, takeSnapshot, restoreSnapshot, saveSnapshotFile, loadSnapshotFile } from "../dist/index.js";
const requests=JSON.parse(readFileSync(new URL("../../../llmrouter/tests/fixtures/canonical-request-identity.json", import.meta.url), "utf8"));
for (const row of requests.rows) test("canonical request identity: "+row.name, () => {
  const identity=identityConfig("canonical-v2",row.namespace);
  const req=RoutingRequest.fromPayload(row.request,identity);
  assert.deepEqual({sticky_key:req.stickyKey(),prompt_fingerprint:req.promptFingerprint(),invalidators_hash:req.invalidatorsFingerprint()},row.expected);
  assert.equal(RoutingRequest.fromPayload({...row.request,identity:{scheme:"canonical-v2",namespace:"evil"}}).identity.scheme,"legacy-v1");
});
test("canonical request rejects non-array tools and accepts optional tools",()=>{
  const payload={messages:[{role:"user",content:"synthetic"}]}, identity=identityConfig("canonical-v2","fixture-pool");
  for (const tools of [{}, "", false, 0]) {
    assert.throws(()=>RoutingRequest.fromPayload({...payload,tools},identity));
  }
  assert.deepEqual(RoutingRequest.fromPayload(payload,identity).tools,[]);
  for (const tools of [null, [], [{name:"lookup"}]]) {
    assert.deepEqual(RoutingRequest.fromPayload({...payload,tools},identity).tools,tools ?? []);
  }
});
test("request handoff and rendezvous",()=>{
  const row=requests.rendezvous, identity=identityConfig("canonical-v2",row.namespace);
  assert.deepEqual(rendezvousRank(row.key,row.nodes,identity),row.rank);
  assert.equal(rendezvousPick(row.key,[...row.nodes].reverse(),identity),row.rank[0]);
  const req=RoutingRequest.fromPayload(requests.rows[0].request,identity);
  const engine=buildEngine(null,undefined,null,identity);
  assert.equal(engine.decide(req).stickyKey,req.stickyKey());
  assert.throws(()=>buildEngine().decide(req),/identity/);
  assert.throws(()=>engine.decide(RoutingRequest.fromPayload(requests.rows[0].request)),/identity/);
});
test("snapshot scope and legacy preservation",()=>{
  const folder=mkdtempSync(join(tmpdir(),"canonical-identity-"));
  try {
    const path=join(folder,"state.json"), legacy=buildEngine();
    saveSnapshotFile(path,legacy);
    const before=readFileSync(path);
    const identity=identityConfig("canonical-v2","test-tenant"), engine=buildEngine(null,undefined,null,identity);
    assert.throws(()=>loadSnapshotFile(path,engine),/mismatch/);
    assert.throws(()=>saveSnapshotFile(path,engine),/mismatch/);
    assert.deepEqual(readFileSync(path),before);
    assert.equal(takeSnapshot(legacy).format,"llmrouter-state-v1");
    const snap=takeSnapshot(engine);
    assert.equal(snap.format,"llmrouter-state-canonical-v2");
    assert.equal(snap.version,2);
    assert.throws(()=>restoreSnapshot(legacy,snap),/snapshot/);
    assert.throws(()=>restoreSnapshot(buildEngine(null,undefined,null,identityConfig("canonical-v2","other")),snap),/mismatch/);
    assert.throws(()=>restoreSnapshot(engine,{...snap,writer_runtime:"python"}),/mismatch/);
  } finally { rmSync(folder,{recursive:true,force:true}); }
});

test("recording rejects a foreign decision or session before mutation",()=>{
  const payload=requests.rows[2].request, identity=identityConfig("canonical-v2","test-tenant");
  const legacy=buildEngine(), canonical=buildEngine(null,undefined,null,identity);
  const old=RoutingRequest.fromPayload(payload), next=RoutingRequest.fromPayload(payload,identity);
  const od=legacy.decide(old), nd=canonical.decide(next);
  assert.equal(old.stickyKey(),next.stickyKey());
  assert.throws(()=>canonical.recordDecision(old,od),/identity/);
  assert.throws(()=>canonical.recordDecision(next,od),/identity/);
  assert.throws(()=>canonical.recordDecision(next,{...nd,sessionKey:"sid:other"}),/identity/);
  assert.equal(canonical.sessions.peek(next.stickyKey()),null);
  canonical.recordDecision(next,nd);
  assert.match(canonical.sessions.peek(next.stickyKey()).invalidatorsHash,/^iv2:/);
});
test("control role change invalidates explicit session",()=>{
  const rows=Object.fromEntries(requests.rows.map(r=>[r.name,r]));
  const id=identityConfig("canonical-v2",rows.explicit.namespace);
  const a=RoutingRequest.fromPayload(rows.explicit.request,id), b=RoutingRequest.fromPayload(rows["explicit-control-role-change"].request,id);
  assert.equal(a.stickyKey(),b.stickyKey());
  assert.notEqual(a.promptFingerprint(),b.promptFingerprint());
  assert.notEqual(a.invalidatorsFingerprint(),b.invalidatorsFingerprint());
});

test("canonical engine rejects shared session store",async()=>{
  const {PolicyEngine}=await import("../dist/index.js"), old=buildEngine();
  const id=identityConfig("canonical-v2","test-tenant");
  assert.throws(()=>new PolicyEngine(old.prices,old.backends,undefined,undefined,old.sessions,null,id),/new engine-owned session store/);
});

test("invalid canonical snapshot files refuse load and direct save",async()=>{
  const {writeFileSync}=await import("node:fs");
  const folder=mkdtempSync(join(tmpdir(),"canonical-state-"));
  try {
    const identity=identityConfig("canonical-v2","test-tenant"), engine=buildEngine(null,undefined,null,identity);
    const state=join(folder,"bad.json"), valid=Buffer.from(JSON.stringify(takeSnapshot(engine)));
    const prefixes=[
      '"identity_namespace":"wrong",','"identity\\u005fnamespace":"wrong",',
      '"format":"llmrouter-state-v1",','"writer_runtime":"wrong",',
      '"nested":{"a":1,"\\u0061":2},','"nonfinite":NaN,','"overflow":1e999,',
      '"invalid_scalar":"\\ud800",',Buffer.concat([Buffer.from('"bad":"'),Buffer.from([0xff]),Buffer.from('",')]),
    ];
    for (const prefix of prefixes) {
      const raw=Buffer.concat([Buffer.from("{"),Buffer.from(prefix),valid.subarray(1)]);
      writeFileSync(state,raw);
      assert.throws(()=>loadSnapshotFile(state,engine),/invalid state snapshot JSON/);
      assert.equal(engine.sessions.size,0);
      assert.throws(()=>saveSnapshotFile(state,engine),/invalid state snapshot JSON/);
      assert.deepEqual(readFileSync(state),raw);
    }
    const legacy=buildEngine();
    const downgraded=Buffer.concat([valid.subarray(0,-1),Buffer.from(',"format":"llmrouter-state-v1"}')]);
    writeFileSync(state,downgraded);
    assert.throws(()=>loadSnapshotFile(state,legacy),/state snapshot/);
    assert.throws(()=>saveSnapshotFile(state,legacy),/state snapshot/);
    assert.deepEqual(readFileSync(state),downgraded);
    writeFileSync(state,JSON.stringify(takeSnapshot(legacy)));
    assert.equal(loadSnapshotFile(state,legacy),true);
  } finally { rmSync(folder,{recursive:true,force:true}); }
});
