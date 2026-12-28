/** The offline routing benchmark reports every case, whatever its speed. */
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const script = fileURLToPath(new URL("../../../llmrouter/eval/routing/benchmark.mjs", import.meta.url));
const rows = new URL("../../../llmrouter/tests/fixtures/routing-benchmark.json", import.meta.url);
const refused = new URL("../../../llmrouter/tests/fixtures/routing-benchmark-refused.json", import.meta.url);
const run = (...args) => spawnSync(process.execPath, [script, ...args], { encoding: "utf8", timeout: 60_000 });

test("smoke reports every case and the pairs Python chooses", () => {
  const result = run("--iterations", "3", "--warmup", "1", "--json");
  assert.equal(result.status, 0, result.stderr);
  const report = JSON.parse(result.stdout);
  assert.equal(report.schema, "llmrouter-routing-benchmark-v1");
  assert.deepEqual([report.evidence, report.iterations, report.warmup], ["synthetic", 3, 1]);
  assert.ok(report.runtime && report.platform);
  const untimed = report.rows.map(({ decision_p50_ms: p50, decision_p95_ms: p95, ...row }) => {
    assert.ok(p50 >= 0 && p50 <= p95, `${p50} ${p95}`);
    return row;
  });
  assert.deepEqual(untimed, JSON.parse(readFileSync(rows, "utf8")));
});

test("a count out of range is refused before any measurement", () => {
  for (const option of ["--iterations", "--warmup"]) {
    for (const value of JSON.parse(readFileSync(refused, "utf8"))) {
      const result = run(`${option}=${value}`);
      assert.deepEqual([result.status, result.stdout], [2, ""], `${option}=${value}`);
      assert.match(result.stderr, /must be a whole number from 1 to 10000/);
    }
  }
});
