/** Real inferred decisions must preserve every client key across snapshots. */
import test from "node:test";
import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { once } from "node:events";
import {
  BackendRegistry, BackendSpec, PolicyEngine, PriceCard, PriceRegistry,
  RoutingRequest, WorkloadResolver, WorkloadSource, identityConfig,
  takeSnapshot, saveSnapshotFile, loadSnapshotFile, createDecideServer,
} from "../dist/index.js";

const clients = ["__proto__", "ordinary-client", "constructor"];
const count = 51;
const model = "fixture-model", backend = "fixture-backend";

function engine(identity) {
  return new PolicyEngine(
    new PriceRegistry(new Map([[model, new PriceCard(model, 1, 1)]])),
    new BackendRegistry([new BackendSpec(backend, {models: [model]})]),
    new WorkloadResolver(), undefined, null, null, identity,
  );
}

function request(identity, client, i) {
  return RoutingRequest.fromPayload({
    client_id: client,
    messages: [
      {role: "system", content: `synthetic application ${i}`},
      {role: "user", content: `synthetic question ${client} ${i}`},
      {role: "assistant", content: "synthetic answer"},
      {role: "user", content: "synthetic follow-up"},
    ],
    constraints: {allowed_pairs: [{model_id: model, backend_id: backend}]},
  }, identity);
}

function checkRoute(decision) {
  assert.deepEqual([decision.modelId, decision.backendId, decision.workload],
    [model, backend, "chat"]);
  assert.deepEqual(decision.candidates.map(c => [c.modelId, c.backendId]),
    [[model, backend]]);
}

function checkOwnRecord(actual, entries) {
  assert.equal(Object.getPrototypeOf(actual), Object.prototype);
  assert.deepEqual(Object.keys(actual), entries.map(([key]) => key));
  for (const [key, value] of entries) {
    assert.deepEqual(Object.getOwnPropertyDescriptor(actual, key),
      {value, enumerable: true, writable: true, configurable: true});
  }
  assert.equal(JSON.stringify(actual), JSON.stringify(Object.fromEntries(entries)));
}

// All requests are to an authenticated disposable loopback sidecar.
async function withSidecar(e, verify) {
  const token = "synthetic-test-token";
  const sidecar = createDecideServer({engine: e, host: "127.0.0.1", token});
  const listening = once(sidecar.server, "listening");
  sidecar.server.listen(0, "127.0.0.1");
  await listening;
  const base = "http://127.0.0.1:" + sidecar.server.address().port;
  const get = async path => {
    const denied = await fetch(base + path);
    assert.equal(denied.status, 401);
    assert.deepEqual(await denied.json(), {error: "unauthorized"});
    const response = await fetch(base + path, {headers: {authorization: `Bearer ${token}`}});
    assert.equal(response.status, 200);
    return response;
  };
  try {
    await verify(get);
  } finally {
    await new Promise(resolve => sidecar.server.close(resolve));
  }
}

async function checkLiveClients(e, want) {
  await withSidecar(e, async get => {
    const stats = await (await get("/stats")).json();
    assert.equal(stats.fingerprints, count);
    assert.deepEqual(stats.volatile_clients, want);
    const metrics = await (await get("/metrics")).text();
    assert.ok(metrics.split("\n").includes(`llmrouter_volatile_clients ${want.length}`));
  });
}

for (const identity of [identityConfig(), identityConfig("canonical-v2", "fixture-client-keys")]) {
  test(`${identity.scheme}: all inferred client keys survive diagnostic and JSON restart`, async t => {
    const e = engine(identity), expected = new Map();
    for (const [clientIndex, client] of clients.entries()) {
      const ids = [];
      for (let i = 0; i < count; i++) {
        const req = request(identity, client, i);
        const d = e.decide(req);
        checkRoute(d);
        assert.equal(d.workloadSource,
          clientIndex === 0 ? WorkloadSource.Structural : WorkloadSource.Fingerprint);
        e.recordDecision(req, d);
        ids.push(req.promptFingerprint());
      }
      assert.equal(new Set(ids).size, count);
      expected.set(client, ids);
    }

    const fpr = e.resolver.fingerprints;
    const entries = [...expected.entries()];
    const counts = clients.map(client => [client, count]);
    assert.equal(fpr.size, count);
    assert.equal(e.decisionCount, count * clients.length);
    assert.deepEqual(fpr.volatileClients(), clients);
    assert.deepEqual(fpr.volatileClients(count), []);
    checkOwnRecord(fpr.cardinalityByClient(), counts);
    checkOwnRecord(fpr.snapshotSeenByClient(), entries);
    await checkLiveClients(e, clients);

    // The published diagnostic is a detached ordinary object, not the Map
    // itself, and its values do not alias the registry's Sets.
    const copy = fpr.snapshotSeenByClient();
    copy["__proto__"].pop();
    delete copy["constructor"];
    checkOwnRecord(fpr.snapshotSeenByClient(), entries);

    // Exercise the same actual save/load entry points used by the sidecar.
    const snap = takeSnapshot(e);
    checkOwnRecord(snap.fingerprints.seen_by_client, entries);
    const dir = mkdtempSync(join(tmpdir(), "llmrouter-fingerprint-client-"));
    t.after(() => rmSync(dir, {recursive: true, force: true}));
    const path = join(dir, "state.json");
    saveSnapshotFile(path, e);
    const raw = JSON.parse(readFileSync(path, "utf8"));
    checkOwnRecord(raw.fingerprints.seen_by_client, entries);
    assert.deepEqual(raw.fingerprints.map, snap.fingerprints.map);

    const restored = engine(identity);
    assert.equal(loadSnapshotFile(path, restored), true);
    const again = restored.resolver.fingerprints;
    assert.equal(again.size, count);
    checkOwnRecord(again.cardinalityByClient(), counts);
    checkOwnRecord(again.snapshotSeenByClient(), entries);
    assert.deepEqual(again.volatileClients(), clients);
    assert.deepEqual(again.volatileClients(count), []);
    assert.deepEqual(takeSnapshot(restored).fingerprints.map, snap.fingerprints.map);
    await checkLiveClients(restored, clients);

    for (const client of clients) {
      const repeated = restored.decide(request(identity, client, 0));
      checkRoute(repeated);
      assert.equal(repeated.workloadSource, WorkloadSource.Fingerprint);
    }
    checkOwnRecord(again.cardinalityByClient(), counts);
    const added = restored.decide(request(identity, clients[0], count));
    checkRoute(added);
    assert.equal(added.workloadSource, WorkloadSource.Structural);
    assert.deepEqual(again.volatileClients(count), [clients[0]]);
    checkOwnRecord(again.cardinalityByClient(),
      [[clients[0], count + 1], [clients[1], count], [clients[2], count]]);
  });

  test(`${identity.scheme}: reserved programmatic backend keys survive authenticated stats`, async () => {
    const ids = ["__proto__", "ordinary-backend", "constructor"];
    const e = new PolicyEngine(
      new PriceRegistry(new Map([[model, new PriceCard(model, 1, 1)]])),
      new BackendRegistry(ids.map(id => new BackendSpec(id, {models: [model]}))),
      new WorkloadResolver(), undefined, null, null, identity,
    );
    const entries = ids.map((id, i) => {
      const h = e.backends.health(id);
      h.inFlight = i + 1;
      h.recordSuccess((i + 1) * 100, 1);
      h.recordFailure("synthetic", null, 2);
      return [id, {
        in_flight: i + 1, error_rate: .5,
        ewma_latency_ms: (i + 1) * 20,
        consecutive_failures: 1, circuit_open: 0,
      }];
    });
    await withSidecar(e, async get => {
      const stats = await (await get("/stats")).json();
      checkOwnRecord(stats.backends, entries);
      const metrics = (await (await get("/metrics")).text()).split("\n");
      assert.deepEqual(metrics.filter(line => line.startsWith("llmrouter_backend_in_flight{")),
        ids.map((id, i) => `llmrouter_backend_in_flight{backend="${id}"} ${i + 1}`));
      assert.deepEqual(metrics.filter(line => line.startsWith("llmrouter_backend_circuit_open{")),
        ids.map(id => `llmrouter_backend_circuit_open{backend="${id}"} 0`));
    });
  });
}
