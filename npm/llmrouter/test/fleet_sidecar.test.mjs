import test from "node:test";
import assert from "node:assert/strict";
import { once } from "node:events";
import { fileURLToPath } from "node:url";
import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { buildEngine, createDecideServer, loadFleet, serveMain } from "../dist/index.js";

const fixture = fileURLToPath(new URL("../../../docs/fleet-config.example.json", import.meta.url));

test("operator fleet controls actual HTTP routing, without bundled candidates", async () => {
  assert.deepEqual(loadFleet(fixture).prices.ids(), ["example/cloud-large", "example/local-small"]);
  const {server} = createDecideServer({fleetConfigPath: fixture, token: "fixture-token"});
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const base = `http://127.0.0.1:${server.address().port}`;
  const headers = {authorization: "Bearer fixture-token", "content-type": "application/json"};
  try {
    const health = await (await fetch(base + "/healthz", {headers})).json();
    assert.equal(health.models, 2);
    assert.equal(health.backends, 2);
    const payload = {messages: [{role: "user", content: "hello"}],
      workload: "chat", session_id: "fixture-a",
      constraints: {allowed_models: ["example/local-small"]}};
    const r = await fetch(base + "/decide", {method: "POST", headers, body: JSON.stringify(payload)});
    assert.equal(r.status, 200);
    const d = await r.json();
    assert.deepEqual([d.model_id, d.backend_id], ["example/local-small", "local-region-a"]);
    payload.constraints.allowed_models = ["gpt-mini-class"];
    const bad = await fetch(base + "/decide", {method: "POST", headers, body: JSON.stringify(payload)});
    assert.equal(bad.status, 422);
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
});

test("invalid or missing fleet configuration fails closed", () => {
  const dir = mkdtempSync(join(tmpdir(), "llmrouter-fleet-test-"));
  try {
    const path = join(dir, "bad.json");
    writeFileSync(path, '{"schema":"llmrouter-fleet-v1","models":[],"backends":[]}');
    assert.throws(() => createDecideServer({fleetConfigPath: path}), /fleet/);
    assert.throws(() => serveMain(["--fleet-config"]), /requires one JSON file/);
    assert.throws(() => serveMain(["--fleet-config", "--port", "8787"]), /requires one JSON file/);
    assert.throws(() => createDecideServer({fleetConfigPath: fixture, engine: buildEngine()}), /choose either/);
    assert.ok(buildEngine().prices.ids().some(id => id.startsWith("gpt")));
  } finally {
    rmSync(dir, {recursive: true, force: true});
  }
});
