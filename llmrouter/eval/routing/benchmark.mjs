/**
 * Time pure routing decisions on synthetic fleets. No provider, network or key.
 *
 * The Python twin is benchmark.py. Both read workload.json and print the same
 * rows. Needs the built package: `npm install && npm run build` in npm/llmrouter.
 */
import { readFileSync } from "node:fs";
import { parseArgs } from "node:util";
import {
  Message, PolicyEngine, RoutingRequest, WorkloadResolver, parseFleet,
} from "../../../npm/llmrouter/dist/index.js";

const WORKLOADS = ["agent", "chat", "rag", "batch", "code", "vision", "unknown"];
const MAX_DECISIONS = 10000; // per row, as in benchmark.py
const USAGE = `usage: benchmark.mjs [--iterations N] [--warmup N] [--json]

  --iterations N  timed decisions per row, 1 to ${MAX_DECISIONS} (default 500)
  --warmup N      untimed decisions before them, 1 to ${MAX_DECISIONS} (default 50)
  --json          print the report as JSON`;

/** `pairs` eligible pairs: every model on every backend. */
function fleet(work, pairs) {
  const models = Array.from({ length: pairs / work.backends.length }, (_, i) => ({
    ...work.model, model_id: `synthetic/model-${String(i).padStart(3, "0")}`, input_per_mtok: 1 + i % 7,
    quality_prior: Object.fromEntries(WORKLOADS.map((name) => [name, 0.5 + i % 9 / 20])),
  }));
  return parseFleet({
    schema: "llmrouter-fleet-v1", models,
    backends: work.backends.map((name, i) => ({
      backend_id: name, models: models.map((model) => model.model_id), deployment: "api", priority: i,
    })),
  });
}

function measure(work, name, pairs, mode, iterations, warmup) {
  const { prices, backends } = fleet(work, pairs);
  const engine = new PolicyEngine(prices, backends, new WorkloadResolver());
  const request = new RoutingRequest(
    work.prompts[name].map((m) => new Message(m.role, m.text.repeat(m.repeat))),
    null, "synthetic-session",
  );
  if (mode === "warm") engine.recordDecision(request, engine.decide(request));
  const decide = mode === "warm"
    ? () => engine.decide(request)
    : () => engine.decide(request, undefined, null, false);

  for (let i = 0; i < warmup; i++) decide();
  const samples = [];
  let decision;
  for (let i = 0; i < iterations; i++) {
    const start = process.hrtime.bigint();
    decision = decide();
    samples.push(Number(process.hrtime.bigint() - start) / 1e6);
  }
  samples.sort((a, b) => a - b);
  if (decision.candidates.length !== pairs || decision.reusedSession !== (mode === "warm")) {
    throw new Error(`${name}/${pairs}/${mode}: the workload does not exercise this case`);
  }
  const middle = Math.floor(iterations / 2);
  const p50 = iterations % 2 ? samples[middle] : (samples[middle - 1] + samples[middle]) / 2;
  return {
    case: name, eligible_pairs: pairs, mode,
    chosen_pair: [decision.modelId, decision.backendId],
    decision_p50_ms: Number(p50.toFixed(4)),
    decision_p95_ms: Number(samples[Math.ceil(95 * iterations / 100) - 1].toFixed(4)), // nearest rank
  };
}

function count(name, text) {
  const value = /^\d{1,9}$/.test(text) ? Number(text) : 0;
  if (value < 1 || value > MAX_DECISIONS) throw new Error(`--${name} must be a whole number from 1 to ${MAX_DECISIONS}`);
  return value;
}

function options() {
  try {
    const { values } = parseArgs({
      options: {
        iterations: { type: "string", default: "500" }, warmup: { type: "string", default: "50" },
        json: { type: "boolean", default: false }, help: { type: "boolean", short: "h", default: false },
      },
    });
    if (values.help) {
      console.log(USAGE);
      process.exit(0);
    }
    return {
      iterations: count("iterations", values.iterations), warmup: count("warmup", values.warmup), json: values.json,
    };
  } catch (error) {
    console.error(`${USAGE}\n\n${error.message}`);
    process.exit(2);
  }
}

const { iterations, warmup, json } = options();
const work = JSON.parse(readFileSync(new URL("workload.json", import.meta.url), "utf8"));
const report = {
  schema: "llmrouter-routing-benchmark-v1", evidence: work.evidence,
  runtime: `Node ${process.versions.node}`, platform: `${process.platform} ${process.arch}`,
  iterations, warmup,
  rows: Object.keys(work.prompts).flatMap((name) => work.eligible_pairs.flatMap((pairs) =>
    ["cold", "warm"].map((mode) => measure(work, name, pairs, mode, iterations, warmup)))),
};
if (json) {
  console.log(JSON.stringify(report, null, 2));
} else {
  console.log(`${report.runtime}, ${report.platform}; ${iterations} synthetic decisions per row`);
  console.log("case  | pairs | mode | p50 ms   | p95 ms   | chosen pair");
  for (const row of report.rows) {
    console.log([
      row.case.padEnd(5), String(row.eligible_pairs).padStart(5), row.mode,
      row.decision_p50_ms.toFixed(4).padStart(8), row.decision_p95_ms.toFixed(4).padStart(8), row.chosen_pair.join("@"),
    ].join(" | "));
  }
}
