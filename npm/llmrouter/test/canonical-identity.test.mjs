import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { canonicalEncode, canonicalDigest, identityConfig } from "../dist/canonical_identity.js";
const rows = JSON.parse(readFileSync(new URL("../../../llmrouter/tests/fixtures/canonical-identity.json", import.meta.url), "utf8"));
for (const row of rows) test("canonical golden bytes and hash: " + row.name, () => {
  assert.equal(Buffer.from(canonicalEncode(row.value)).toString("hex"), row.bytes_hex);
  assert.equal(canonicalDigest("golden", row.value), row.digest);
});
test("key order, types and domain", () => {
  assert.deepEqual(canonicalEncode({"2":2,"1":1}), canonicalEncode({"1":1,"2":2}));
  assert.equal(new Set([null,false,0,"0",[],{}].map(x => canonicalDigest("x",x))).size, 6);
  assert.notEqual(canonicalDigest("a","b"), canonicalDigest("ab",""));
  assert.notDeepEqual(canonicalEncode("é"),canonicalEncode("e\u0301"));
});
for (const [i,value] of [NaN,Infinity,2**53,1e20,"\ud800",{"\udfff":0},new Set(),new Date(),undefined,[,],{get x(){return 0;}}].entries()) test("reject noncanonical " + i, () => {
  assert.throws(()=>canonicalEncode(value));
});
test("bounds and config", () => {
  const cycle=[];cycle.push(cycle);
  assert.throws(()=>canonicalEncode(cycle),/nesting/);
  assert.throws(()=>canonicalEncode("a".repeat(16*1024*1024)),/byte limit/);
  assert.equal(identityConfig("canonical-v2","tenant-a").namespace,"tenant-a");
  for (const args of [["canonical-v2",null],["canonical-v2"," "],["wrong",null],["legacy-v1","tenant"],["canonical-v2","\ud800"]]) assert.throws(()=>identityConfig(...args));
});
