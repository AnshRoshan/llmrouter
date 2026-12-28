#!/usr/bin/env node
/**
 * CLI: `npx llmrouter explain|eval|calibrate` — the pure decision layer,
 * no keys, no network. Mirrors `python -m llmrouter`. `serve` delegates to
 * the decide-sidecar (see serve.ts).
 */
import { VERSION } from "./version.js";
import { readFileSync, realpathSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { TextDecoder } from "node:util";
import { loadFleetWithDigest, rejectDuplicateKeys } from "./fleet_config.js";
import { DEFAULT_CONFIG, PolicyEngine, type RouterConfig, type Weights } from "./policy.js";
import { BackendRegistry, BackendSpec } from "./backends.js";
import { QualityModel } from "./learning.js";
import { PriceRegistry } from "./pricing.js";
import { serveMain } from "./serve.js";
import { WorkloadResolver } from "./signals.js";
import {
  type AllowedPair,
  type Constraints,
  DeploymentClass,
  Message,
  RoutingRequest,
  WorkloadClass,
} from "./types.js";

const DECISION_LATENCY_ALARM_MS = 10.0;

export function pureEngine(
  config?: RouterConfig, qualityModel: QualityModel | null = null,
): PolicyEngine {
  const prices = new PriceRegistry();
  const ids = prices.ids();
  const backends = new BackendRegistry([
    new BackendSpec("anthropic", {
      deployment: DeploymentClass.Api,
      models: ids.filter((m) => m.startsWith("claude")),
      priority: 0,
    }),
    new BackendSpec("openai", {
      deployment: DeploymentClass.Api,
      models: ids.filter((m) => m.startsWith("gpt")),
      priority: 1,
    }),
  ]);
  return new PolicyEngine(
    prices, backends, new WorkloadResolver(), config, null, qualityModel,
  );
}

/** `--quality-model path` — a checkpoint trained by `python -m llmrouter train`. */
export function qualityModelFrom(
  args: Map<string, string>,
): QualityModel | null {
  const path = args.get("quality-model");
  if (!path) return null;
  return QualityModel.fromJson(JSON.parse(readFileSync(path, "utf8")));
}

/**
 * Case-file metadata. Case files are shared between runtimes, so the
 * snake_case keys are canonical (Python convention); the camelCase reads are
 * a compat fallback for older TS-only files.
 */
interface CaseMeta {
  messages?: { role: string; content: unknown }[];
  text?: string;
  prompt?: string;
  system?: string;
  workload?: string;
  session_id?: string;
  sessionId?: string;
  tools?: { name?: string; [k: string]: unknown }[];
  retrieved?: string[];
  tags?: string[];
  client_id?: string;
  clientId?: string;
  constraints?: {
    max_cost_usd?: number | null;
    max_latency_ms?: number | null;
    require_tools?: boolean;
    allowed_models?: string[] | null;
    allowed_pairs?: unknown;
  };
  expected_model?: string;
  expectedModel?: string;
  expected_backend?: string;
  expected_candidate_pairs?: unknown;
  expected_workload?: string;
  expectedWorkload?: string;
  expected_tier?: string;
  expectedTier?: string;
  expect_reused_session?: boolean;
  expectReusedSession?: boolean;
  expect_switch?: boolean | null;
  expectSwitch?: boolean | null;
  pair_id?: string;
  pairId?: string;
  perturbed?: boolean;
}

export function loadCases(path: string): { lineno: number; meta: CaseMeta; messages: Message[] }[] {
  const raw = path === "-" ? readFileSync(0, "utf8") : readFileSync(path, "utf8");
  const cases: { lineno: number; meta: CaseMeta; messages: Message[] }[] = [];
  for (const [i, line] of raw.split("\n").entries()) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) continue;
    const lineno = i + 1;
    let row: unknown;
    try {
      row = JSON.parse(trimmed);
    } catch (err) {
      if (!(err instanceof SyntaxError)) throw err;
      throw new Error(`line ${lineno}: invalid JSON`);
    }
    if (typeof row !== "object" || row === null || Array.isArray(row)) {
      throw new Error(`line ${lineno}: expected a JSON object`);
    }
    const obj = row as CaseMeta;
    let messages: Message[];
    if (obj.messages) {
      // Content passes through UNCOERCED: a string stays a string and a
      // content-block array (image, tool_result) stays an array, so
      // structural inference (hasBlockType) can see it.
      messages = obj.messages.map(
        (m) => new Message(m.role, m.content as Message["content"]),
      );
    } else {
      const text = obj.text ?? obj.prompt;
      if (text === undefined) {
        throw new Error(`line ${lineno}: case needs 'messages' or 'text'`);
      }
      messages = [new Message("user", text)];
    }
    checkPairFields(lineno, obj);
    cases.push({ lineno, meta: obj, messages });
  }
  return cases;
}

/** Read a list of pairs exactly as the wire's `constraints.allowed_pairs`. */
function pairsFrom(raw: unknown): readonly AllowedPair[] {
  return RoutingRequest.fromPayload({
    messages: [{}], constraints: { allowed_pairs: raw },
  }).constraints.allowedPairs!;
}

function checkPairFields(lineno: number, meta: CaseMeta): void {
  const constraints = meta.constraints ?? {};
  if ("allowed_pairs" in constraints) {
    try {
      pairsFrom(constraints.allowed_pairs);
    } catch (err) {
      throw new Error(`line ${lineno}: ${(err as Error).message}`);
    }
  }
  if ("expected_candidate_pairs" in meta) {
    try {
      pairsFrom(meta.expected_candidate_pairs);
    } catch {
      throw new Error(
        `line ${lineno}: expected_candidate_pairs must be an array of model_id/backend_id pairs`,
      );
    }
  }
  if ("expected_backend" in meta
    && (typeof meta.expected_backend !== "string" || !meta.expected_backend)) {
    throw new Error(`line ${lineno}: expected_backend must be a backend ID`);
  }
}

/** The set of pairs as JSON. An ID may hold any separator, so only equal sets give equal text. */
function pairSetJson(pairs: readonly { modelId: string; backendId: string }[]): string {
  const keys = pairs.map((p) => JSON.stringify([p.modelId, p.backendId]));
  return `[${[...new Set(keys)].sort().join(",")}]`;
}

function caseRequest(meta: CaseMeta, messages: Message[], defaultWorkload: string): RoutingRequest {
  // "auto" (the default) passes workload=null so the resolver's declared/
  // inferred/fallback paths actually run — assuming "chat" up front would mask
  // the entire inference layer an eval suite exists to test.
  const raw = meta.workload ?? defaultWorkload;
  const workload = raw && raw !== "auto"
    ? WorkloadClass[capitalize(raw) as keyof typeof WorkloadClass] ?? null
    : null;
  // A case-level system prompt is part of the fingerprint material, so it is
  // ALSO the isolation mechanism (mirrors Python _case_request).
  const msgs = meta.system
    ? [new Message("system", meta.system), ...messages]
    : messages;
  const c = meta.constraints ?? {};
  const constraints: Constraints = {
    maxCostUsd: c.max_cost_usd ?? null,
    maxLatencyMs: c.max_latency_ms ?? null,
    requireTools: Boolean(c.require_tools),
    allowedModels: c.allowed_models ?? null,
    ...("allowed_pairs" in c ? { allowedPairs: pairsFrom(c.allowed_pairs) } : {}),
  };
  return new RoutingRequest(
    msgs,
    workload,
    meta.session_id ?? meta.sessionId ?? null,
    null,
    meta.tools ?? [],
    meta.retrieved ?? [],
    meta.tags ?? [],
    constraints,
    null,
    null,
    null,
    meta.client_id ?? meta.clientId ?? null,
  );
}

function capitalize(s: string): string {
  return s.length === 0 ? s : s[0].toUpperCase() + s.slice(1);
}

function strongModels(engine: PolicyEngine, workload: WorkloadClass): Set<string> {
  const byModel = new Map<string, number>();
  for (const c of engine.prices.all()) byModel.set(c.modelId, c.quality(workload));
  let top = -Infinity;
  for (const q of byModel.values()) if (q > top) top = q;
  return new Set([...byModel.entries()].filter(([, q]) => q === top).map(([m]) => m));
}

function cmdExplain(args: Map<string, string>): number {
  const messages: Message[] = [];
  if (args.get("system")) messages.push(new Message("system", args.get("system")!));
  messages.push(new Message("user", args.get("prompt") ?? ""));
  const workload = args.get("workload");
  const req = new RoutingRequest(
    messages,
    workload ? WorkloadClass[capitalize(workload) as keyof typeof WorkloadClass] : null,
    args.get("session-id") ?? null,
  );
  console.log(pureEngine(undefined, qualityModelFrom(args)).decide(req).explain());
  return 0;
}

/** Quality-prior rank names, best first (mirrors Python TIER_NAMES). */
const TIER_NAMES = ["strong", "mid", "weak"];

/** Group the cards into tiers by quality prior for the workload (priors only —
 * a loaded checkpoint shifts blends, not tier membership). */
function tierModels(
  engine: PolicyEngine, workload: WorkloadClass,
): Record<string, Set<string>> {
  const qualities = new Map<string, number>();
  for (const c of engine.prices.all()) qualities.set(c.modelId, c.quality(workload));
  const values = [...new Set(qualities.values())].sort((a, b) => b - a);
  const tiers: Record<string, Set<string>> = Object.create(null);
  for (const [i, q] of values.entries()) {
    const name = TIER_NAMES[i] ?? `tier${i}`;
    tiers[name] = new Set(
      [...qualities].filter(([, mq]) => mq === q).map(([m]) => m),
    );
  }
  return tiers;
}

/** Nearest-rank p95. */
function p95(xs: number[]): number {
  const s = [...xs].sort((a, b) => a - b);
  const idx = Math.max(0, Math.min(s.length - 1, Math.ceil(s.length * 0.95) - 1));
  return s[idx];
}

export interface EvalReport {
  schema: string;
  /** Present only for an explicitly loaded, validated custom fleet. */
  fleet_config_sha256?: string;
  cases: number;
  routed: number;
  unroutable: number[];
  routing_mix: Record<string, number>;
  avg_quality: number;
  best_selection_rate: number | null;
  est_cost_usd: number;
  est_cost_frontier_baseline_usd: number;
  savings_vs_frontier_pct: number | null;
  per_workload: Record<string, {
    n: number; avg_quality: number; mix: Record<string, number>;
    misroutes: number; tier_violations: number;
  }>;
  decision_p50_ms: number | null;
  decision_p95_ms: number | null;
  misroutes: string[];
  workload_mismatches: string[];
  tier_violations: string[];
  /** Only with a pair assertion, so that other reports keep their fields. */
  pair_violations?: string[];
  stickiness: {
    asserted_turns: number; reused: number; switched: number;
    violations: string[];
  };
  robustness: { pairs: number; agreed: number; agreement_rate: number | null };
}

/** Configured model IDs can coincide with Object.prototype member names.
 * Preserve the existing plain-object report API while creating own counters. */
function incrementMix(mix: Record<string, number>, modelId: string): void {
  if (Object.hasOwn(mix, modelId)) mix[modelId] += 1;
  else Object.defineProperty(mix, modelId, {value: 1, writable: true, enumerable: true, configurable: true});
}

/** Run every case through the engine and produce the eval report — the TS
 * mirror of Python's cli.evaluate_cases, same math, same semantics. The
 * engine carries its own session store and recordDecision is exactly the
 * decide-sidecar's pin, so shared-session lines are sticky like production. */
export function evaluateCases(
  engine: PolicyEngine,
  cases: { lineno: number; meta: CaseMeta; messages: Message[] }[],
  defaultWorkload = "auto",
  measureLatency = true,
): EvalReport {
  const mix: Record<string, number> = {};
  const perWl: EvalReport["per_workload"] = {};
  const wlQ: Record<string, number[]> = {};
  const qualities: number[] = [];
  let chosenCost = 0;
  let frontierCost = 0;
  let bestSelectionHits = 0;
  const latencies: number[] = [];
  const misroutes: string[] = [];
  const workload_mismatches: string[] = [];
  const tier_violations: string[] = [];
  const pair_violations: string[] = [];
  const unroutable: number[] = [];
  let reused = 0;
  let switched = 0;
  let asserted_turns = 0;
  const stickinessViolations: string[] = [];
  const pairPicks = new Map<string, [string, string][]>();

  const bucket = (wl: string) => {
    if (!perWl[wl]) {
      perWl[wl] = { n: 0, avg_quality: 0, mix: {}, misroutes: 0, tier_violations: 0 };
    }
    return perWl[wl];
  };

  for (const { lineno, meta, messages } of cases) {
    const req = caseRequest(meta, messages, defaultWorkload);
    try {
      engine.validateAllowedPairs(req);
    } catch (err) {
      throw new Error(`line ${lineno}: ${(err as Error).message}`);
    }
    let decision;
    try {
      decision = engine.decide(req);
    } catch {
      unroutable.push(lineno);
      continue;
    }
    // Pin the session for THIS turn so the next line of a shared sequence is
    // sticky — mirroring the decide-sidecar exactly.
    engine.recordDecision(req, decision);

    if (measureLatency) {
      const t0 = process.hrtime.bigint();
      engine.decide(req);
      latencies.push(Number(process.hrtime.bigint() - t0) / 1e6);
    }

    const card = engine.prices.require(decision.modelId);
    const chosen = decision.candidates.find(
      (c) => c.modelId === decision.modelId && c.backendId === decision.backendId,
    );
    const q = chosen ? chosen.quality : card.quality(decision.workload);
    qualities.push(q);
    if (chosen) chosenCost += chosen.costUsd;

    // Frontier-only baseline: the best-quality candidate's cost on THIS case
    // (ties take the first, the engine's own tie-break order).
    let oracle: { quality: number; costUsd: number } | null = null;
    for (const c of decision.candidates) {
      if (!oracle || c.quality > oracle.quality) {
        oracle = { quality: c.quality, costUsd: c.costUsd };
      }
    }
    if (oracle) {
      frontierCost += oracle.costUsd;
      if (chosen && chosen.quality >= oracle.quality - 1e-9) {
        bestSelectionHits += 1;
      }
    }

    const wl = String(decision.workload);
    const b = bucket(wl);
    b.n += 1;
    incrementMix(b.mix, decision.modelId);
    (wlQ[wl] ??= []).push(q);

    incrementMix(mix, decision.modelId);
    const expected = meta.expected_model ?? meta.expectedModel;
    if (expected && decision.modelId !== expected) {
      misroutes.push(`line ${lineno}: expected ${expected}, got ${decision.modelId}`);
      b.misroutes += 1;
    }
    if (meta.expected_backend && decision.backendId !== meta.expected_backend) {
      pair_violations.push(
        `line ${lineno}: expected backend ${JSON.stringify(meta.expected_backend)}, `
          + `got ${JSON.stringify(decision.backendId)}`,
      );
    }
    if ("expected_candidate_pairs" in meta) {
      const want = pairSetJson(pairsFrom(meta.expected_candidate_pairs));
      const got = pairSetJson(decision.candidates);
      if (got !== want) {
        pair_violations.push(`line ${lineno}: expected candidate pairs ${want}, got ${got}`);
      }
    }
    const expectedWl = meta.expected_workload ?? meta.expectedWorkload;
    if (expectedWl && String(decision.workload) !== expectedWl) {
      workload_mismatches.push(
        `line ${lineno}: expected workload ${expectedWl}, resolved ` +
          `${String(decision.workload)} (source=${String(decision.workloadSource)})`,
      );
    }
    const tier = meta.expected_tier ?? meta.expectedTier;
    if (tier) {
      const tiers = tierModels(engine, decision.workload);
      if (!tiers[tier]?.has(decision.modelId)) {
        const members = [...(tiers[tier] ?? [])].sort().join(", ") || "?";
        tier_violations.push(
          `line ${lineno}: expected tier ${tier} (${members}), got ${decision.modelId}`,
        );
        b.tier_violations += 1;
      }
    }
    const hasStickyAssert = "expect_reused_session" in meta
      || "expectReusedSession" in meta
      || "expect_switch" in meta
      || "expectSwitch" in meta;
    if (hasStickyAssert) {
      asserted_turns += 1;
      if (decision.reusedSession) reused += 1;
      if (decision.switched) switched += 1;
      const wantReused = Boolean(
        meta.expect_reused_session ?? meta.expectReusedSession ?? false,
      );
      if (wantReused && !decision.reusedSession) {
        stickinessViolations.push(`line ${lineno}: expected a reused session, was cold`);
      }
      const expectSwitch = meta.expect_switch ?? meta.expectSwitch;
      if (expectSwitch !== undefined && expectSwitch !== null
        && decision.switched !== Boolean(expectSwitch)) {
        stickinessViolations.push(
          `line ${lineno}: expected switched=${Boolean(expectSwitch)}, got ${decision.switched}`,
        );
      }
    }
    const pairId = meta.pair_id ?? meta.pairId;
    if (pairId) {
      const picks = pairPicks.get(pairId) ?? [];
      picks.push([decision.modelId, decision.backendId]);
      pairPicks.set(pairId, picks);
    }
  }

  for (const [wl, qs] of Object.entries(wlQ)) {
    perWl[wl].avg_quality = round(qs.reduce((a, b) => a + b, 0) / qs.length, 4);
  }

  let pairAgreed = 0;
  for (const picks of pairPicks.values()) {
    if (picks.length >= 2 && picks.every((p) => p[0] === picks[0][0]
      && p[1] === picks[0][1])) {
      pairAgreed += 1;
    }
  }

  const p50 = latencies.length > 0 ? median(latencies) : NaN;
  const p95v = latencies.length > 0 ? p95(latencies) : NaN;
  const avgQ = qualities.length > 0
    ? qualities.reduce((a, b) => a + b, 0) / qualities.length
    : 0;
  const savings = frontierCost > 0
    ? round((frontierCost - chosenCost) / frontierCost * 100.0, 2)
    : null;

  return {
    schema: "llmrouter-eval-v1",
    cases: cases.length,
    routed: qualities.length,
    unroutable,
    routing_mix: mix,
    avg_quality: round(avgQ, 4),
    best_selection_rate: qualities.length > 0
      ? round(bestSelectionHits / qualities.length, 4)
      : null,
    est_cost_usd: round(chosenCost, 6),
    est_cost_frontier_baseline_usd: round(frontierCost, 6),
    savings_vs_frontier_pct: savings,
    per_workload: perWl,
    decision_p50_ms: Number.isNaN(p50) ? null : round(p50, 3),
    decision_p95_ms: Number.isNaN(p95v) ? null : round(p95v, 3),
    misroutes,
    workload_mismatches,
    tier_violations,
    stickiness: {
      asserted_turns, reused, switched, violations: stickinessViolations,
    },
    robustness: {
      pairs: pairPicks.size,
      agreed: pairAgreed,
      agreement_rate: pairPicks.size > 0 ? round(pairAgreed / pairPicks.size, 4) : null,
    },
    ...(cases.some(({ meta }) => "expected_backend" in meta || "expected_candidate_pairs" in meta)
      ? { pair_violations } : {}),
  };
}

/** Drift gate: named diffs vs a committed baseline. Baselines are written by
 * the PYTHON eval in snake_case (they are the single committed artifact), so
 * the keys here read snake_case while the current report is camelCase.
 * Latency is deliberately NOT compared — it is wall-clock. */
export function baselineFailures(
  report: EvalReport, baseline: Record<string, any>,
): string[] {
  const failures: string[] = [];
  const EPS = 1e-9;
  const bq = baseline.avg_quality;
  if (typeof bq === "number" && report.avg_quality < bq - EPS) {
    failures.push(`avg_quality regressed: ${report.avg_quality} < baseline ${bq}`);
  }
  const br = baseline.best_selection_rate;
  if (typeof br === "number" && report.best_selection_rate !== null
    && report.best_selection_rate < br - EPS) {
    failures.push(
      `best_selection_rate regressed: ${report.best_selection_rate} < baseline ${br}`,
    );
  }
  const bs = baseline.savings_vs_frontier_pct;
  if (typeof bs === "number" && report.savings_vs_frontier_pct !== null
    && report.savings_vs_frontier_pct < bs - EPS) {
    failures.push(
      `savings_vs_frontier_pct regressed: ${report.savings_vs_frontier_pct}% < baseline ${bs}%`,
    );
  }
  const ra = baseline.robustness?.agreement_rate;
  if (typeof ra === "number" && report.robustness.agreement_rate !== null
    && report.robustness.agreement_rate < ra - EPS) {
    failures.push(
      `robustness agreement regressed: ${report.robustness.agreement_rate} < baseline ${ra}`,
    );
  }
  for (const key of ["misroutes", "tier_violations", "workload_mismatches", "pair_violations",
    "unroutable"]) {
    const b = baseline[key] ?? [];
    // Report keys are snake_case on the wire (same convention as the
    // baseline), so baseline keys are report keys directly.
    const cur = report[key as keyof EvalReport] as unknown[] | null;
    if (Array.isArray(cur) && cur.length > b.length) {
      failures.push(`${key} grew: ${cur.length} vs baseline ${b.length}`);
    }
  }
  const sv = baseline.stickiness?.violations ?? [];
  if (report.stickiness.violations.length > sv.length) {
    failures.push(
      `stickiness violations grew: ${report.stickiness.violations.length} vs baseline ${sv.length}`,
    );
  }
  return failures;
}

function mapping(value: unknown): value is Record<string, any> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}
function finite(value: unknown): boolean {
  return typeof value === "number" && Number.isFinite(value);
}
function optionalMetric(value: unknown): boolean { return value === null || finite(value); }
function validScopedBaseline(value: Record<string, any>): boolean {
  return value.schema === "llmrouter-eval-v1" && finite(value.avg_quality) &&
    optionalMetric(value.best_selection_rate) && optionalMetric(value.savings_vs_frontier_pct) &&
    mapping(value.robustness) && optionalMetric(value.robustness.agreement_rate) &&
    mapping(value.stickiness) && Array.isArray(value.stickiness.violations) &&
    ["misroutes", "tier_violations", "workload_mismatches", "unroutable"].every(key => Array.isArray(value[key])) &&
    (!Object.hasOwn(value, "pair_violations") || Array.isArray(value.pair_violations));
}

function readBaseline(path: string): Record<string, any> {
  // Validate before output/overwrite. Avoid parser diagnostics that can echo
  // arbitrary input, and reject duplicate scope keys (also escaped spellings).
  const text = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(readFileSync(path));
  const value: unknown = JSON.parse(text);
  rejectDuplicateKeys(text);
  if (!mapping(value)) throw new Error("invalid baseline mapping");
  return value;
}

function cmdEval(args: Map<string, string>, flags: Set<string>): number {
  const minQuality = Number(args.get("min-quality") ?? 0);
  const config = {
    ...DEFAULT_CONFIG,
    weights: { ...DEFAULT_CONFIG.weights, minQuality } as Weights,
  };
  const fleetPath = args.get("fleet-config");
  let fleet: ReturnType<typeof loadFleetWithDigest> | undefined;
  if (fleetPath !== undefined) {
    try { fleet = loadFleetWithDigest(fleetPath); }
    catch { console.error("error: cannot read fleet config"); return 2; }
  }
  const ci = flags.has("ci");
  const baselinePath = args.get("baseline");
  let baseline: Record<string, any> | undefined;
  if (baselinePath !== undefined && (ci || fleet !== undefined)) {
    try { baseline = readBaseline(baselinePath); }
    catch { console.error("error: cannot read baseline"); return 2; }
    const scoped = Object.hasOwn(baseline, "fleet_config_sha256");
    if (fleet !== undefined ? !scoped || baseline.fleet_config_sha256 !== fleet.digest : scoped) {
      console.error("error: baseline fleet scope does not match selected fleet");
      return 2;
    }
    if (fleet !== undefined && !validScopedBaseline(baseline)) {
      console.error("error: cannot read baseline");
      return 2;
    }
  }
  const qualityModel = qualityModelFrom(args);
  const engine = fleet === undefined ? pureEngine(config, qualityModel) : new PolicyEngine(
    fleet.prices, fleet.backends, new WorkloadResolver(), config, null, qualityModel,
  );
  const cases = loadCases(args.get("data")!);
  if (cases.length === 0) {
    console.error("no cases found in", args.get("data"));
    return 2;
  }

  const report = evaluateCases(engine, cases, args.get("workload") ?? "auto");
  if (fleet !== undefined) report.fleet_config_sha256 = fleet.digest;

  const writeBaseline = args.get("write-baseline");
  if (writeBaseline) {
    // The committed baseline artifact is snake_case (Python convention) with
    // recursively sorted keys, so a baseline written from either runtime is a
    // stable, diffable artifact.
    const baselineObj = {
      schema: report.schema,
      ...(fleet !== undefined ? {fleet_config_sha256: fleet.digest} : {}),
      cases: report.cases,
      routed: report.routed,
      unroutable: report.unroutable,
      routing_mix: report.routing_mix,
      avg_quality: report.avg_quality,
      best_selection_rate: report.best_selection_rate,
      est_cost_usd: report.est_cost_usd,
      est_cost_frontier_baseline_usd: report.est_cost_frontier_baseline_usd,
      savings_vs_frontier_pct: report.savings_vs_frontier_pct,
      per_workload: report.per_workload,
      decision_p50_ms: report.decision_p50_ms,
      decision_p95_ms: report.decision_p95_ms,
      misroutes: report.misroutes,
      workload_mismatches: report.workload_mismatches,
      tier_violations: report.tier_violations,
      stickiness: report.stickiness,
      robustness: report.robustness,
      ...(report.pair_violations ? { pair_violations: report.pair_violations } : {}),
    };
    writeFileSync(writeBaseline, sortedJson(baselineObj) + "\n", "utf8");
    console.log(`baseline written -> ${writeBaseline}`);
  }

  const json = flags.has("json");
  if (json) {
    console.log(JSON.stringify(report, null, 2));
  } else {
    console.log(
      `cases: ${report.cases}  routed: ${report.routed}  unroutable: ${report.unroutable.length}`,
    );
    console.log(`routing mix: ${JSON.stringify(report.routing_mix)}`);
    console.log(
      `avg quality: ${report.avg_quality.toFixed(3)}  best-selection: ` +
        `${report.best_selection_rate === null ? "n/a" : report.best_selection_rate.toFixed(3)}  ` +
        `est cost: $${report.est_cost_usd.toFixed(5)}`,
    );
    if (report.savings_vs_frontier_pct !== null) {
      console.log(
        `vs frontier-only baseline: $${report.est_cost_frontier_baseline_usd.toFixed(5)} -> ` +
          `$${report.est_cost_usd.toFixed(5)} (${report.savings_vs_frontier_pct.toFixed(1)}% saved)`,
      );
    }
    console.log(
      `decision p50: ${report.decision_p50_ms === null ? "n/a" : report.decision_p50_ms.toFixed(2)}ms  ` +
        `p95: ${report.decision_p95_ms === null ? "n/a" : report.decision_p95_ms.toFixed(2)}ms`,
    );
    for (const [items, label] of [
      [report.misroutes, "misroutes"],
      [report.workload_mismatches, "workload mismatches"],
      [report.tier_violations, "tier violations"],
      [report.pair_violations ?? [], "pair violations"],
    ] as [string[], string][]) {
      if (items.length > 0) {
        console.log(`${label} (${items.length}):`);
        for (const m of items.slice(0, 10)) console.log(`  ${m}`);
      }
    }
    if (report.stickiness.violations.length > 0) {
      console.log(`stickiness violations (${report.stickiness.violations.length}):`);
      for (const m of report.stickiness.violations.slice(0, 10)) console.log(`  ${m}`);
    }
    if (report.robustness.pairs > 0) {
      console.log(`robustness pairs: ${report.robustness.agreed}/${report.robustness.pairs} agreed`);
    }
  }

  if (ci) {
    const failures: string[] = [];
    if (report.routed > 0 && report.avg_quality < Number(args.get("quality-floor") ?? 0.75)) {
      failures.push(
        `avg quality ${report.avg_quality.toFixed(3)} < floor ${Number(args.get("quality-floor") ?? 0.75).toFixed(3)}`,
      );
    }
    if (report.unroutable.length > 0) failures.push(`${report.unroutable.length} case(s) unroutable`);
    if (report.misroutes.length > 0 && flags.has("fail-on-misroute")) {
      failures.push(`${report.misroutes.length} misroute(s) vs expected_model`);
    }
    if (report.tier_violations.length > 0) {
      failures.push(`${report.tier_violations.length} tier violation(s)`);
    }
    if (report.workload_mismatches.length > 0) {
      failures.push(`${report.workload_mismatches.length} workload mismatch(es)`);
    }
    if (report.pair_violations?.length) {
      failures.push(`${report.pair_violations.length} pair violation(s)`);
    }
    if (report.stickiness.violations.length > 0) {
      failures.push(`${report.stickiness.violations.length} stickiness violation(s)`);
    }
    if (report.robustness.pairs > 0 && report.robustness.agreed < report.robustness.pairs) {
      failures.push(
        `${report.robustness.pairs - report.robustness.agreed} robustness pair(s) disagree`,
      );
    }
    if (report.decision_p50_ms !== null
      && report.decision_p50_ms > DECISION_LATENCY_ALARM_MS) {
      failures.push(
        `decision p50 ${report.decision_p50_ms.toFixed(2)}ms > ${DECISION_LATENCY_ALARM_MS.toFixed(0)}ms`,
      );
    }

    let gateLabel = "CI gate";
    if (baseline !== undefined) {
      failures.push(...baselineFailures(report, baseline));
      gateLabel = `CI gate vs baseline ${baselinePath}`;
    }

    if (json && failures.length > 0) {
      console.log(JSON.stringify({ gate: "failed", failures }, null, 2));
    } else if (json) {
      console.log(JSON.stringify({ gate: "passed" }, null, 2));
    } else if (failures.length > 0) {
      console.log(`${gateLabel} FAILED: ${failures.join("; ")}`);
    } else {
      console.log(
        `${gateLabel} passed (floor ${Number(args.get("quality-floor") ?? 0.75).toFixed(2)}, ` +
          `latency <${DECISION_LATENCY_ALARM_MS.toFixed(0)}ms)`,
      );
    }
    if (failures.length > 0) return 1;
  }
  return 0;
}

function cmdCalibrate(args: Map<string, string>): number {
  const cases = loadCases(args.get("data")!);
  const target = Number(args.get("target-strong-pct") ?? 0.5);
  const base = pureEngine().config;
  const rows: { threshold: number; share: number; unroutable: number }[] = [];

  for (let i = 0; i < 20; i++) {
    const threshold = Math.round(0.05 * i * 100) / 100;
    const engine = pureEngine({
      ...base,
      weights: { ...base.weights, minQuality: threshold } as Weights,
    });
    let strongHits = 0;
    let unroutable = 0;
    for (const { meta, messages } of cases) {
      const req = caseRequest(meta, messages, args.get("workload") ?? "chat");
      try {
        const d = engine.decide(req);
        if (strongModels(engine, d.workload).has(d.modelId)) strongHits += 1;
      } catch {
        unroutable += 1;
      }
    }
    rows.push({ threshold, share: strongHits / cases.length, unroutable });
  }
  const valid = rows.filter((r) => r.unroutable < cases.length);
  if (valid.length === 0) {
    console.error("every threshold unrouted every case");
    return 2;
  }
  const best = valid.reduce((a, b) =>
    Math.abs(a.share - target) < Math.abs(b.share - target) ? a : b);
  console.log(`calibrated min_quality = ${best.threshold.toFixed(2)} ` +
    `(target ${target.toFixed(2)}, achieved ${best.share.toFixed(3)} on ${cases.length} cases)`);
  return 0;
}

function median(xs: number[]): number {
  const s = [...xs].sort((a, b) => a - b);
  const mid = Math.floor(s.length / 2);
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2;
}

/** JSON with recursively sorted keys — the compact counterpart of Python's
 * json.dump(..., sort_keys=True), so artifacts written from either runtime
 * serialize the same fields in the same order. */
function sortedJson(value: unknown): string {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value) ?? "null";
  }
  if (Array.isArray(value)) return `[${value.map(sortedJson).join(",")}]`;
  const entries = Object.entries(value as Record<string, unknown>)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${sortedJson(v)}`).join(",")}}`;
}

/** Match Python round on binary input without prematurely rounding x*10^d.
 * toFixed handles near-half values from the original double. For a true tie,
 * x*2^(d+1) is an odd integer; select the even decimal neighbor. Report
 * magnitudes/precisions use safe integer arithmetic in this tie branch. */
export function roundEvalMetric(x: number, digits: number): number {
  const binary = x * (2 ** (digits + 1));
  const twiceScaled = binary * (5 ** digits);
  if (Number.isSafeInteger(binary) && Math.abs(binary % 2) === 1 &&
      Number.isSafeInteger(twiceScaled)) {
    const lower = Math.floor(twiceScaled / 2);
    return (lower % 2 === 0 ? lower : lower + 1) / (10 ** digits);
  }
  return Number(x.toFixed(digits));
}
const round = roundEvalMetric;

export function runCli(argv: string[]): number {
  const [command, ...rest] = argv;
  const args = new Map<string, string>();
  const flags = new Set<string>();
  for (let i = 0; i < rest.length; i++) {
    const a = rest[i];
    // The eval scope must never silently fall back to bundled cards. Support
    // both explicit option spellings, and reject empty/missing values and
    // duplicate scoped fleet options, including mixed spellings.
    if (command === "eval") {
      const name = a.split("=", 1)[0];
      if (name !== "--fleet-config" && name.length > 2 &&
          ("--fleet-config".startsWith(name) || name.startsWith("--fleet"))) {
        console.error("error: specify --fleet-config exactly once with a file path");
        return 2;
      }
      const match = /^--(fleet-config|baseline|write-baseline)(?:=([\s\S]*))?$/.exec(a);
      if (match) {
        const key = match[1];
        if (key === "fleet-config" && args.has(key)) {
          console.error("error: --fleet-config must be supplied once");
          return 2;
        }
        const value = match[2] !== undefined ? match[2] : rest[i + 1];
        if (!value || (match[2] === undefined && value.startsWith("--"))) {
          console.error(`error: --${key} requires one path`);
          return 2;
        }
        args.set(key, value);
        if (match[2] === undefined) i++;
        continue;
      }
    } else if ((command === "explain" || command === "calibrate") && /^--fleet-config(?:=|$)/.test(a)) {
      console.error("error: --fleet-config is supported by eval and serve only");
      return 2;
    }
    if (a.startsWith("--")) {
      if (i + 1 < rest.length && !rest[i + 1].startsWith("--")) {
        args.set(a.slice(2), rest[i + 1]);
        i++;
      } else {
        flags.add(a.slice(2));
      }
    }
  }
  try {
    if (command === "version" || command === "--version" || flags.has("version")) {
      console.log(`llmrouter ${VERSION}`);
      return 0;
    }
    switch (command) {
      case "explain":
        if (!args.has("prompt")) {
          console.error("usage: llmrouter explain --prompt \"...\" [--system S] [--workload W]");
          return 2;
        }
        return cmdExplain(args);
      case "eval":
        if (!args.has("data")) {
          console.error(
            "usage: llmrouter eval --data cases.jsonl [--ci] [--json] [--quality-floor 0.75] " +
              "[--baseline report.json] [--write-baseline report.json] [--quality-model ckpt.json] [--fleet-config path]",
          );
          return 2;
        }
        return cmdEval(args, flags);
      case "calibrate":
        if (!args.has("data")) {
          console.error("usage: llmrouter calibrate --data cases.jsonl [--target-strong-pct 0.5]");
          return 2;
        }
        return cmdCalibrate(args);
      case "serve":
        return serveMain(rest);
      default:
        console.error(
          "llmrouter — cache-aware LLM routing (decision engine)\n" +
            "usage: llmrouter <explain|eval|calibrate|serve|version> [options]",
        );
        return command ? 2 : 0;
    }
  } catch (err) {
    console.error(`error: ${err instanceof Error ? err.message : err}`);
    return 2;
  }
}

// Support both direct invocation and the package's symlinked npm bin.
function isEntryPoint(): boolean {
  try {
    return !!process.argv[1] && realpathSync(process.argv[1]) === fileURLToPath(import.meta.url);
  } catch {
    return false;
  }
}

if (isEntryPoint()) {
  // Do not call process.exit: serveMain has installed a long-lived listener.
  process.exitCode = runCli(process.argv.slice(2));
}
