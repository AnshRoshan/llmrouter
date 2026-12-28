import assert from "node:assert/strict";
import { once } from "node:events";
import { mkdtempSync, mkdirSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { buildEngine, createDecideServer } from "../dist/index.js";
import { identityConfig } from "../dist/canonical_identity.js";

async function withServer(options, callback) {
  const { server } = createDecideServer(options);
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const base = `http://127.0.0.1:${server.address().port}`;
  const post = async body => {
    const response = await fetch(base + "/decide", {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    return [response.status, await response.json()];
  };
  try {
    await callback(post, base);
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
}

const request = { messages: [{ role: "user", content: "synthetic request" }] };
const internal = [500, { error: "internal error" }];

for (const canonical of [false, true]) {
  test(`HTTP single and batch conceal actual autosave path failures (canonical=${canonical})`, async () => {
    const dir = mkdtempSync(join(tmpdir(), "llmrouter-error-"));
    const missing = join(dir, "synthetic-private-state-directory");
    const statePath = join(missing, "state.json");
    const identity = canonical ? identityConfig("canonical-v2", "fixture-namespace") : undefined;
    try {
      // First boot treats missing state as normal. Autosave then fails with a
      // real ENOENT whose message contains the private path.
      await withServer({ statePath, identity }, async (post, base) => {
        assert.deepEqual(await post(request), internal);
        assert.deepEqual(await post({ requests: [request] }), internal);
        assert.equal((await fetch(base + "/healthz")).status, 200);
        mkdirSync(missing);
        const [status, result] = await post(request);
        assert.equal(status, 200);
        assert.ok(result.model_id && result.backend_id);
      });
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
}

test("arbitrary internal errors and thrown strings never escape legacy preflight/decision", async () => {
  const engine = buildEngine();
  for (const method of ["validateAllowedPairs", "decide"]) {
    const original = engine[method];
    for (const thrown of [new Error("synthetic-private-token\n    at /private/internal.ts:123"), "synthetic-private-string"]) {
      engine[method] = () => { throw thrown; };
      try {
        await withServer({ engine }, async post => {
          assert.deepEqual(await post(request), internal);
          assert.deepEqual(await post({ requests: [request] }), internal);
        });
      } finally {
        engine[method] = original;
      }
    }
  }
});

test("expected validation and no-route outcomes retain useful public guidance", async () => {
  await withServer({}, async post => {
    for (const [body, error] of [
      [{}, "payload needs a non-empty 'messages' array"],
      [{ ...request, observed_usage: { cache_read_tokens: -1 } }, "observed_usage.cache_read_tokens must be a non-negative safe integer"],
      [{ ...request, workload: "synthetic-secret-workload" }, "unknown workload"],
      [{ ...request, constraints: { allowed_pairs: [{ model_id: "synthetic-private-model", backend_id: "unconfigured" }] } }, "allowed_pairs contains unknown model/backend pair"],
    ]) {
      assert.deepEqual(await post(body), [400, { error }]);
      assert.deepEqual(await post({ requests: [body] }), [400, { error }]);
    }
    const none = { ...request, constraints: { allowed_pairs: [] } };
    const expected = [422, { error: "allowed_pairs explicitly empty; no eligible routes" }];
    assert.deepEqual(await post(none), expected);
    assert.deepEqual(await post({ requests: [none] }), expected);
    const filtered = await post({ ...request, constraints: { allowed_models: ["unavailable"] } });
    assert.equal(filtered[0], 422);
    assert.match(filtered[1].error, /every candidate was filtered out; check hard constraints/);
    assert.equal((await post(request))[0], 200);
  });
  await withServer({identity: identityConfig("canonical-v2", "fixture-namespace")}, async post => {
    assert.deepEqual(await post({}), [400, {error: "invalid request"}]);
    const none = {...request, constraints: {allowed_pairs: []}};
    assert.deepEqual(await post(none), [422, {error: "unroutable"}]);
    assert.equal((await post(request))[0], 200);
  });
});
