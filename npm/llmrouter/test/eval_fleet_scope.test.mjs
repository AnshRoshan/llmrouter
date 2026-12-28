import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { loadFleet, loadFleetWithDigest } from "../dist/index.js";

const CLI = fileURLToPath(new URL("../dist/cli.js", import.meta.url));
const example = version => readFileSync(new URL(`../../../docs/fleet-config${version === 2 ? ".v2" : ""}.example.json`, import.meta.url));
const digest = raw => createHash("sha256").update(raw).digest("hex");
const run = (...args) => spawnSync(process.execPath, [CLI, "eval", ...args], {encoding:"utf8", timeout:15000});
function room(t) {
  const dir = mkdtempSync(join(tmpdir(),"llmrouter-eval-scope-"));
  t.after(() => rmSync(dir,{recursive:true,force:true}));
  const v1 = join(dir,"v1.json"), v2 = join(dir,"v2.json"), data = join(dir,"cases.jsonl");
  writeFileSync(v1,example(1)); writeFileSync(v2,example(2));
  writeFileSync(data,'{"text":"xxxx","workload":"chat"}\n');
  return {dir,v1,v2,data};
}
function succeeded(result) { assert.equal(result.status,0,result.stderr + result.stdout); }
function rejected(result, message) {
  assert.equal(result.status,2,result.stderr + result.stdout);
  assert.equal(result.stdout,"");
  if (typeof message === "string") assert.equal(result.stderr.trim(),message);
  else assert.match(result.stderr,message);
}
const mismatch = "error: baseline fleet scope does not match selected fleet";
const badBaseline = "error: cannot read baseline";

test("loader retains old shape and hashes the exact validated bytes; both fleet versions evaluate", t => {
  const {dir,v1,v2,data} = room(t);
  assert.deepEqual(Object.keys(loadFleet(v1)).sort(),["backends","prices"]);
  const secondPath = join(dir,"copy.json");
  for (const file of [v1,v2]) {
    const bytes = readFileSync(file);
    const loaded = loadFleetWithDigest(file);
    assert.equal(loaded.digest,digest(bytes));
    assert.equal(loaded.prices.hasPairTariffs,file === v2);
    writeFileSync(secondPath,bytes);
    assert.equal(loadFleetWithDigest(secondPath).digest,loaded.digest);
    writeFileSync(secondPath,Buffer.concat([bytes,Buffer.from("\n")]));
    assert.notEqual(loadFleetWithDigest(secondPath).digest,loaded.digest);
    const report = run("--data",data,`--fleet-config=${file}`,"--json");
    succeeded(report);
    const value = JSON.parse(report.stdout);
    assert.equal(value.fleet_config_sha256,loaded.digest);
    assert.equal(value.routed,1);
    assert.ok(Object.keys(value.routing_mix).every(id=>loaded.prices.get(id)));
  }
  const plain = run("--data",data,"--json"); succeeded(plain);
  assert.equal(Object.hasOwn(JSON.parse(plain.stdout),"fleet_config_sha256"),false);
});

test("custom/bundled baseline scope and exact bytes fail before output or compared baseline rewrite", t => {
  const {dir,v1,v2,data} = room(t);
  const bundled = join(dir,"bundled.json"), scoped = join(dir,"scoped.json"), copy = join(dir,"copy.json");
  succeeded(run("--data",data,"--write-baseline",bundled));
  succeeded(run("--data",data,"--fleet-config",v2,"--write-baseline",scoped));
  const oldBundled = readFileSync(bundled,"utf8"), oldScoped = readFileSync(scoped,"utf8");
  assert.equal(Object.hasOwn(JSON.parse(oldBundled),"fleet_config_sha256"),false);
  assert.equal(JSON.parse(oldScoped).fleet_config_sha256,digest(readFileSync(v2)));
  writeFileSync(copy,readFileSync(v2));
  succeeded(run("--data",data,"--fleet-config",copy,"--ci","--quality-floor","0","--baseline",scoped));
  writeFileSync(copy,Buffer.concat([readFileSync(v2),Buffer.from("\n")]));
  for (const [fleet,baseline,before] of [
    [[],scoped,oldScoped], [["--fleet-config",v2],bundled,oldBundled],
    [["--fleet-config",v1],scoped,oldScoped], [["--fleet-config",copy],scoped,oldScoped],
  ]) {
    rejected(run("--data",data,...fleet,"--ci","--baseline",baseline,"--write-baseline",baseline,"--json"),mismatch);
    assert.equal(readFileSync(baseline,"utf8"),before);
  }
  // Even without --ci a custom scope preflights the explicitly compared input.
  rejected(run("--data",data,"--fleet-config",v2,"--baseline",bundled,"--write-baseline",bundled),mismatch);
  assert.equal(readFileSync(bundled,"utf8"),oldBundled);
});

test("malformed compared baselines are rejected without output, scope bypass, or overwrite", t => {
  const {dir,v2,data} = room(t);
  const baseline = join(dir,"bad.json"), hash = digest(readFileSync(v2));
  const duplicate = `{"fleet_config_sha256":"bad","fleet_config_sha256":"${hash}"}`;
  const escaped = `{"fleet_config_sha256":"bad","fleet_config_sha\\u0032\\u0035\\u0036":"${hash}"}`;
  for (const raw of ["[]","null","{\"private-content-marker\"",duplicate,escaped,`{"fleet_config_sha256":"${hash}"}`]) {
    writeFileSync(baseline,raw);
    rejected(run("--data",data,"--fleet-config",v2,"--ci","--baseline",baseline,"--write-baseline",baseline),badBaseline);
    assert.equal(readFileSync(baseline,"utf8"),raw);
  }
  writeFileSync(baseline,'{"fleet_config_sha256":null}');
  rejected(run("--data",data,"--ci","--baseline",baseline),mismatch);
  writeFileSync(baseline,'{}');
  rejected(run("--data",data,"--fleet-config",v2,"--baseline",baseline),mismatch);
  succeeded(run("--data",data,"--fleet-config",v2,"--write-baseline",baseline));
  const bad = JSON.parse(readFileSync(baseline,"utf8"));
  bad.avg_quality = "missing";
  writeFileSync(baseline,JSON.stringify(bad));
  rejected(run("--data",data,"--fleet-config",v2,"--baseline",baseline),badBaseline);
});

test("fleet config flags cannot silently select bundled routing", t => {
  const {dir,v2,data} = room(t);
  const baseline = join(dir,"untouched.json"); writeFileSync(baseline,"sentinel");
  for (const variant of [
    ["--fleet-config"],["--fleet-config",""],["--fleet-config="],
    ["--fleet-config",v2,"--fleet-config",v2],[`--fleet-config=${v2}`,"--fleet-config",v2],
    ["--fleet-config",v2,`--fleet-config=${v2}`], ["--fleet-conf",v2],
    [`--fleet-conf=${v2}`], ["--fleet-config-extra",v2],
  ]) {
    rejected(run("--data",data,"--write-baseline",baseline,...variant),/^error: .*--fleet-config/);
    assert.equal(readFileSync(baseline,"utf8"),"sentinel");
  }
  rejected(run("--data",data,"--fleet-config",join(dir,"not-found.json")),"error: cannot read fleet config");
  const invalid = join(dir,"invalid.json"); writeFileSync(invalid,'{"api_key":"synthetic-private-marker"}');
  rejected(run("--data",data,"--fleet-config",invalid),"error: cannot read fleet config");
  rejected(run("--data",data,"--fleet-config",v2,"--baseline"),/error: --baseline/);
  rejected(run("--data",data,"--fleet-config",v2,"--baseline="),/error: --baseline/);
});

test("exact configured model IDs that coincide with JS Object.prototype members count as numbers", t => {
  const {dir,data} = room(t);
  const f = JSON.parse(example(1));
  const ids = ["constructor","toString","hasOwnProperty"];
  f.models = ids.map(model_id => ({...f.models[0],model_id}));
  f.backends = ids.map((model_id,i) => ({...f.backends[0],backend_id:`fixture-${i}`,models:[model_id]}));
  const path = join(dir,"prototype-models.json"); writeFileSync(path,JSON.stringify(f));
  const rows = ids.flatMap((model_id,i) => [0,1].map(turn=>({text:"xxxx",workload:"chat",session_id:`${i}-${turn}`,
    constraints:{allowed_pairs:[{model_id,backend_id:`fixture-${i}`}]},expected_model:model_id,expected_backend:`fixture-${i}`})));
  writeFileSync(data, rows.map(row=>JSON.stringify(row)).join("\n")+"\n");
  const result = run("--data",data,"--fleet-config",path,"--json"); succeeded(result);
  const report = JSON.parse(result.stdout);
  const expected = Object.fromEntries(ids.map(id=>[id,2]));
  assert.deepEqual(report.routing_mix,expected);
  assert.deepEqual(report.per_workload.chat.mix,expected);
  assert.equal(report.routed,6);
  assert.deepEqual(report.misroutes,[]);
  assert.deepEqual(report.pair_violations,[]);
});

test("custom baseline scanner distinguishes long escaped values from duplicated fields", t => {
  const {dir,v2,data} = room(t);
  const baseline = join(dir,"long-baseline.json");
  succeeded(run("--data",data,"--fleet-config",v2,"--write-baseline",baseline));
  const original = JSON.parse(readFileSync(baseline,"utf8"));
  // A large valid string can contain what looks like a duplicate scope key.
  const note = '\\"fleet_config_sha256\":{[]}🙂'.repeat(8_192);
  const raw = JSON.stringify({...original, note, metadata:[{field:1},{field:2}]});
  writeFileSync(baseline,raw);
  succeeded(run("--data",data,"--fleet-config",v2,"--ci","--quality-floor","0","--baseline",baseline));
  for (const bad of [
    raw.slice(0,-1) + ',"fleet_config_sha\\u0032\\u0035\\u0036"' + " \t\r\n".repeat(8_192) + ':"' + original.fleet_config_sha256 + '"}',
    raw.slice(0,-1) + ',"extra":{"field":1,"fiel\\u0064":2}}',
  ]) {
    writeFileSync(baseline,bad);
    rejected(run("--data",data,"--fleet-config",v2,"--ci","--baseline",baseline,"--write-baseline",baseline,"--json"),badBaseline);
    assert.equal(readFileSync(baseline,"utf8"),bad);
  }
});
