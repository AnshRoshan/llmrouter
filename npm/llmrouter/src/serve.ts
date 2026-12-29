/**
 * `llmrouter serve` — the decision engine as an HTTP decide-sidecar.
 *
 *   POST /decide   {RoutingRequest payload}  -> {Decision payload}
 *                  {"requests": [payload, ...]} -> {"decisions": [...]}
 *   GET  /stats    session/backend telemetry
 *   GET  /healthz  liveness + fleet size + version
 *
 * Wire-compatible with the Python `llmrouter serve` (same snake_case payloads)
 * and with `llmrouter-state-v1` snapshots via store.ts, so a LiteLLM/Bifrost/
 * custom gateway can point at either runtime.
 *
 * Feedback loop across the HTTP boundary: include
 *   "observed_usage": {cache_read_tokens, cache_write_tokens, ...}
 * with the NEXT request — the counters the gateway saw from the provider —
 * and the learned hit rate for this session is updated before deciding.
 */
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { createHash, timingSafeEqual } from "node:crypto";
import { readFileSync, renameSync, writeFileSync } from "node:fs";
import { NoEligibleRouteError, PolicyEngine, DEFAULT_CONFIG, type RouterConfig } from "./policy.js";
import { BackendRegistry, BackendSpec } from "./backends.js";
import { AffinityOutcomeCoordinator, affinityFinalReceiptPayload, type AffinityCoordinatorOptions } from "./affinity_outcomes.js";
import { CANONICAL_V2, DEFAULT_IDENTITY, identityConfig, type IdentityConfig } from "./canonical_identity.js";
import { nowMonotonic } from "./clock.js";
import { QualityModel } from "./learning.js";
import { OutcomeLedger, OutcomeLedgerError, feedbackReceiptPayload, finalReceiptPayload } from "./outcomes.js";
import { PriceRegistry } from "./pricing.js";
import { loadFleet, rejectDuplicateKeys } from "./fleet_config.js";
import { WorkloadResolver } from "./signals.js";
import { restoreSnapshot, takeSnapshot, validateSnapshotIdentity, type Snapshot } from "./store.js";
import { decisionFields, TraceSink, usageFields } from "./trace.js";
import { DEFAULT_MAX_BYTES as DEFAULT_TRACE_MAX_BYTES } from "./trace.js";
import { DEFAULT_MAX_FILES as DEFAULT_TRACE_MAX_FILES } from "./trace.js";
import { metricsText, renderLiveHtml } from "./traceview.js";
import { LiveCostEstimate } from "./telemetry.js";
import { DeploymentClass, RequestValidationError, RoutingRequest, type Decision } from "./types.js";
import { VERSION } from "./version.js";

const MAX_BODY_BYTES = 10 * 1024 * 1024;
const MAX_BATCH = 256;
const MAX_JSON_DEPTH = 128;
const STRICT_V2_PATHS = new Set(["/decide/v2", "/feedback/v2", "/feedback/v2/final"]);
const AFFINITY_PATHS = new Set(["/decide/v2/affinity", "/feedback/v2/affinity", "/feedback/v2/affinity/final"]);
const AFFINITY_LOOPBACK_HOSTS = new Set(["127.0.0.1", "::1"]);
const AFFINITY_REQUEST_KEYS = new Set(["request_id","session_ref","messages","workload","agent_profile",
  "tools","retrieved","tags","constraints","expected_turns","expected_gap_s","expected_generation_s"]);
const AFFINITY_CONSTRAINT_KEYS = new Set(["max_cost_usd","max_latency_ms","budget_remaining_usd",
  "residency_tags","require_tools","allowed_models","allowed_pairs"]);
const AFFINITY_ROLES = new Set(["system","developer","user","assistant","tool","function"]);
const AFFINITY_DEFAULTS = {
  session_ttl_s:3600, pending_ttl_s:3600, decision_ttl_s:3600,
  max_sessions:1024, max_pending:1024, max_decisions:1024, max_pairs:64, max_attempts:16,
};
const CAPABILITIES = ["allowed_pairs_v1"];
const CAPABILITY_HEADER = "X-LLMRouter-Capabilities";
const OUTCOME_SCOPE = "authenticated-gateway";
/** Simultaneous open connections before the server refuses new ones. */
const MAX_CONNECTIONS = 256;
const DEFAULT_READ_TIMEOUT_S = 15;

export interface Sidecar {
  server: Server;
  engine: PolicyEngine;
  statePath: string | null;
  trace: TraceSink | null;
}

export function buildEngine(
  qualityModel: QualityModel | null = null, config?: RouterConfig,
  fleetConfigPath?: string | null,
  identity: IdentityConfig = DEFAULT_IDENTITY,
): PolicyEngine {
  if (fleetConfigPath != null) {
    const { prices, backends } = loadFleet(fleetConfigPath);
    return new PolicyEngine(
      prices, backends, new WorkloadResolver(), config ?? DEFAULT_CONFIG,
      null, qualityModel, identity,
    );
  }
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
    prices, backends, new WorkloadResolver(), config ?? DEFAULT_CONFIG,
    null, qualityModel, identity,
  );
}

function readBody(req: IncomingMessage): Promise<string> {
  return new Promise((resolve, reject) => {
    req.on("aborted", () => reject(new Error("incomplete request body")));
    req.on("error", () => reject(new Error("incomplete request body")));
    const header = req.headers["content-length"];
    let expected: number | null = null;
    if (header !== undefined) {
      if (typeof header !== "string" || !/^[0-9]{1,20}$/.test(header)) {
        reject(new Error("invalid content-length"));
        return;
      }
      expected = Number(header);
      if (!Number.isSafeInteger(expected) || expected <= 0 || expected > MAX_BODY_BYTES) {
        reject(new Error("body must be 10MB or less"));
        return;
      }
    }
    const chunks: Buffer[] = [];
    let size = 0;
    let tooLarge = false;
    req.on("data", (c: Buffer) => {
      if (tooLarge) return;
      size += c.length;
      if (size > MAX_BODY_BYTES) {
        tooLarge = true;
        chunks.length = 0;
        // Discard the rest without buffering. The handler sends a bounded
        // error response with Connection: close, rather than destroying the
        // socket before the gateway receives a response.
        reject(new Error("body must be 10MB or less"));
        return;
      }
      chunks.push(c);
    });
    req.on("end", () => {
      if (tooLarge) return;
      if (expected !== null && expected !== size) {
        reject(new Error("incomplete request body"));
        return;
      }
      // Match Python's strict UTF-8 decoding. Buffer.toString silently
      // substitutes U+FFFD for invalid bytes, masking invalid input.
      try {
        resolve(new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(chunks)));
      } catch {
        reject(new Error("invalid UTF-8"));
      }
    });
  });
}

function send(res: ServerResponse, status: number, obj: unknown,
  extraHeaders: Record<string, string> = {}): void {
  const body = JSON.stringify(obj);
  res.writeHead(status, {
    "content-type": "application/json",
    ...extraHeaders,
  });
  res.end(body);
}

// Scope observations to the engine instance, not its durable routing snapshot.
// A restored session may be used for new reports but has no priced-row history.
const usageCostEstimates = new WeakMap<PolicyEngine, LiveCostEstimate>();
function usageCostEstimate(engine: PolicyEngine): LiveCostEstimate {
  let estimate = usageCostEstimates.get(engine);
  if (!estimate) {
    estimate = new LiveCostEstimate();
    usageCostEstimates.set(engine, estimate);
  }
  return estimate;
}

/** The live telemetry snapshot in the Python stats() wire shape — one source
 * of truth for /stats, /metrics and /ui (snake_case, mirrored keys). */
function liveStats(engine: PolicyEngine): Record<string, unknown> {
  const backends: Record<string, unknown> = {};
  for (const h of engine.backends.allHealth()) {
    // Programmatic backend names may overlap inherited object properties.
    Object.defineProperty(backends, h.backendId, {
      value: {
        in_flight: h.inFlight, error_rate: h.errorRate,
        ewma_latency_ms: h.ewmaLatencyMs,
        consecutive_failures: h.consecutiveFailures,
        circuit_open: h.openUntil ? 1 : 0,
      },
      enumerable: true, writable: true, configurable: true,
    });
  }
  const estimate = usageCostEstimate(engine).snapshot();
  return {
    decisions: engine.decisionCount,
    estimated_cost_usd: Number((estimate.subtotal_usd ?? 0).toFixed(6)),
    cost_estimate: estimate,
    misroutes: 0,
    sessions: engine.sessions.stats(),
    backends,
    fingerprints: engine.resolver.fingerprints.size,
    volatile_clients: engine.resolver.fingerprints.volatileClients(),
  };
}

interface ObservedUsage {
  inputTokens: number;
  outputTokens: number;
  cacheReadTokens: number;
  cacheWriteTokens: number;
  cacheMissTokens?: number;
  cacheWrite1hTokens?: number;
  billableCountersKnown: boolean;
}

interface Prepared {
  request: RoutingRequest;
  usage: ObservedUsage | null;
  requestId: string | null;
}

function isObject(value: unknown): value is Record<string, any> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Bound nesting before JSON.parse and the duplicate-key scanner allocate. */
function checkJsonDepth(text: string): void {
  let depth = 0, quoted = false, escaped = false;
  for (let i = 0; i < text.length; i++) {
    const char = text[i];
    if (quoted) {
      if (escaped) escaped = false;
      else if (char === "\\") escaped = true;
      else if (char === '"') quoted = false;
    } else if (char === '"') quoted = true;
    else if (char === "{" || char === "[") {
      if (++depth > MAX_JSON_DEPTH) throw new Error("payload JSON nesting exceeds limit");
    } else if (char === "}" || char === "]") depth--;
  }
  // JSON.parse still validates syntax, structure and escapes.
}

function validateUnicode(value: unknown, finiteNumbers = false): void {
  const stack: unknown[] = [value];
  while (stack.length) {
    const item = stack.pop();
    if (typeof item === "string") {
      for (const character of item) {
        const code = character.codePointAt(0)!;
        if (code >= 0xd800 && code <= 0xdfff) {
          throw new Error("payload contains invalid Unicode scalar values");
        }
      }
    } else if (finiteNumbers && typeof item === "number" && !Number.isFinite(item)) {
      throw new Error("payload contains a nonfinite JSON number");
    } else if (Array.isArray(item)) {
      for (const entry of item) stack.push(entry);
    } else if (isObject(item)) {
      for (const [key, entry] of Object.entries(item)) stack.push(key, entry);
    }
  }
}

function counter(value: unknown, name: string): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) {
    throw new RequestValidationError(`observed_usage.${name} must be a non-negative safe integer`);
  }
  return value;
}

function parseUsage(raw: unknown): ObservedUsage | null {
  if (raw === null || raw === undefined) return null;
  if (!isObject(raw)) throw new RequestValidationError("observed_usage must be a JSON object");
  if (!Object.keys(raw).length) return null;
  const usage: ObservedUsage = {
    inputTokens: counter(raw.input_tokens ?? 0, "input_tokens"),
    outputTokens: counter(raw.output_tokens ?? 0, "output_tokens"),
    cacheReadTokens: counter(raw.cache_read_tokens ?? 0, "cache_read_tokens"),
    cacheWriteTokens: counter(raw.cache_write_tokens ?? 0, "cache_write_tokens"),
    billableCountersKnown: ["input_tokens", "output_tokens", "cache_read_tokens",
      "cache_write_tokens"].some((name) => raw[name] != null),
  };
  if (raw.cache_miss_tokens != null) {
    usage.cacheMissTokens = counter(raw.cache_miss_tokens, "cache_miss_tokens");
  }
  if (raw.cache_write_1h_tokens != null) {
    usage.cacheWrite1hTokens = counter(raw.cache_write_1h_tokens, "cache_write_1h_tokens");
    if (usage.cacheWrite1hTokens > usage.cacheWriteTokens) {
      throw new RequestValidationError("observed_usage.cache_write_1h_tokens exceeds cache_write_tokens");
    }
  }
  return usage;
}

function parseRequestId(value: unknown): string | null {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "number" && Number.isSafeInteger(value)) value = String(value);
  if (typeof value !== "string" || value.length > 256 || /[^!-~]/.test(value)) {
    throw new RequestValidationError("request_id must be a visible ASCII string of at most 256 characters or a safe integer");
  }
  return value;
}

function validateNumber(value: unknown, name: string): void {
  if (value != null && (typeof value !== "number" || !Number.isFinite(value)
    || value < 0 || value > Number.MAX_SAFE_INTEGER)) {
    throw new RequestValidationError(`${name} must be a non-negative finite number`);
  }
}

/** Preflight every row before mutating affinity or writing trace events. */
function prepare(payload: unknown, engine: PolicyEngine): Prepared {
  if (!isObject(payload)) throw new RequestValidationError("batch items must be JSON objects");
  if (!Array.isArray(payload.messages) || !payload.messages.length) {
    throw new RequestValidationError("payload needs a non-empty 'messages' array");
  }
  for (const message of payload.messages) {
    if (!isObject(message)) throw new RequestValidationError("messages must contain JSON objects");
    if ("role" in message && typeof message.role !== "string") {
      throw new RequestValidationError("message.role must be a string when supplied");
    }
    const content = "content" in message ? message.content : "";
    if (typeof content !== "string" && !Array.isArray(content)) {
      throw new RequestValidationError("message.content must be a string or array");
    }
    if (Array.isArray(content) && content.some((block) => !isObject(block) && typeof block !== "string")) {
      throw new RequestValidationError("message content blocks must be objects or strings");
    }
  }
  for (const name of ["session_id", "agent_profile", "client_id", "workload"]) {
    if (payload[name] != null && typeof payload[name] !== "string") {
      throw new RequestValidationError(`${name} must be a string`);
    }
  }
  for (const name of ["tools", "retrieved", "tags"]) {
    if (payload[name] != null && !Array.isArray(payload[name])) {
      throw new RequestValidationError(`${name} must be an array`);
    }
  }
  if ((payload.tools ?? []).some((tool: unknown) => !isObject(tool))) {
    throw new RequestValidationError("tools must contain JSON objects");
  }
  for (const name of ["retrieved", "tags"]) {
    if ((payload[name] ?? []).some((value: unknown) => typeof value !== "string")) {
      throw new RequestValidationError(`${name} must contain strings`);
    }
  }
  for (const name of ["expected_turns", "expected_gap_s", "expected_generation_s"]) {
    validateNumber(payload[name], name);
  }
  const constraints = payload.constraints;
  if (constraints != null) {
    if (!isObject(constraints)) throw new RequestValidationError("constraints must be a JSON object");
    for (const name of ["max_cost_usd", "max_latency_ms", "budget_remaining_usd"]) {
      validateNumber(constraints[name], `constraints.${name}`);
    }
    for (const name of ["residency_tags", "allowed_models"]) {
      const value = constraints[name];
      if (value != null && (!Array.isArray(value)
          || value.some((entry: unknown) => typeof entry !== "string"))) {
        throw new RequestValidationError(`constraints.${name} must be an array of strings`);
      }
    }
    if (constraints.require_tools != null && typeof constraints.require_tools !== "boolean") {
      throw new RequestValidationError("constraints.require_tools must be boolean");
    }
  }
  // Operator selection, never a caller-provided namespace or scheme.
  const request = RoutingRequest.fromPayload(payload, engine.identity);
  engine.validateAllowedPairs(request);
  return {
    request,
    usage: parseUsage(payload.observed_usage),
    requestId: parseRequestId(payload.request_id),
  };
}

function decideOne(
  engine: PolicyEngine, row: Prepared, trace: TraceSink | null,
  statePath: string | null,
): Record<string, unknown> {
  const { request, usage, requestId } = row;
  // Feedback refers to the previous known pinned turn, not this decision.
  // Learn precisely once before scoring. Unknown sessions contribute only
  // unpriced coverage, never cache learning or price attribution.
  if (usage) {
    const previous = engine.sessions.peek(request.stickyKey());
    const now = nowMonotonic();
    // Match the legacy lookup's deadline boundary without touching LRU.
    // Missing/expired prior feedback is unpriced, not a way to revive a pin.
    const sess = previous && Number.isFinite(now) && Number.isFinite(previous.expiresAt)
      && (previous.expiresAt === 0 || now <= previous.expiresAt) ? previous : null;
    const tracker = usageCostEstimate(engine);
    const spec = sess ? engine.backends.spec(sess.pinnedBackend) : undefined;
    const card = sess ? engine.prices.get(sess.pinnedModel) : undefined;
    const allowedModels = new Set(request.constraints.allowedModels ?? []);
    const modelAllowed = sess && (allowedModels.size === 0 || allowedModels.has(sess.pinnedModel));
    if (sess && spec && card && spec.supports(sess.pinnedModel)
        && request.allowsPair(sess.pinnedModel, sess.pinnedBackend) && modelAllowed) {
      sess.recordUsage(usage.cacheReadTokens, usage.cacheMissTokens ?? usage.cacheWriteTokens);
      engine.sessions.put(sess, now);
      // Same disjoint token/card calculation whether or not tracing is enabled.
      // Missing billing buckets cannot be inferred from optional miss metadata.
      const writes1h = usage.cacheWrite1hTokens ?? 0;
      const validRates = [card.inputPerMtok, card.outputPerMtok,
        card.cache.readMult, card.cache.writeMult5m, card.cache.writeMult1h]
        .every((rate) => Number.isFinite(rate) && rate >= 0);
      // Legacy feedback cannot establish which exact pair actually served.
      // With any absolute tariffs, leave all legacy usage costs unknown even
      // for a presumed non-overridden pin. This does not change cache feedback.
      const price = !engine.prices.hasPairTariffs && usage.billableCountersKnown && validRates
        ? card.inputCost(usage.inputTokens)
          + card.cacheReadCost(usage.cacheReadTokens)
          + card.cacheWriteCost(usage.cacheWriteTokens - writes1h)
          + card.cacheWriteCost(writes1h, "1h")
          + card.outputCost(usage.outputTokens)
        : null;
      const measured = tracker.record(price);
      if (trace) {
        trace.write("usage", usageFields(request.stickyKey(), sess.pinnedModel, usage, measured));
      }
    } else {
      // Unknown, stale or currently ineligible pair: coverage only.
      tracker.record(null);
    }
  }
  const decision = engine.decide(request);
  engine.recordDecision(request, decision);
  if (trace) {
    trace.write("decision", {
      ...decisionFields(request, decision),
      ...(requestId !== null ? { request_id: requestId } : {}),
    });
  }
  // Persist successful rows on both paths, including any completed prefix of
  // a batch that subsequently fails. Match Python autosave semantics.
  if (statePath) saveSnapshotFile(statePath, engine);
  return decision.toPayload();
}

/** Public wire errors are chosen only from explicit validation/outcome types.
 * Never use arbitrary Error.message, stack or String(error) in a response. */
function sendRequestError(res: ServerResponse, engine: PolicyEngine, err: unknown): void {
  if (engine.identity.scheme === CANONICAL_V2) {
    return send(res, 400, { error: "invalid request" });
  }
  if (err instanceof RequestValidationError) {
    return send(res, 400, { error: err.publicMessage });
  }
  return send(res, 500, { error: "internal error" });
}

function sendDecisionError(res: ServerResponse, engine: PolicyEngine, err: unknown): void {
  if (err instanceof NoEligibleRouteError) {
    const error = engine.identity.scheme === CANONICAL_V2 ? "unroutable"
      : err.emptyPairs ? "allowed_pairs explicitly empty; no eligible routes"
      : "every candidate was filtered out; check hard constraints (residency, context window, tool support) and backend health";
    return send(res, 422, { error });
  }
  return send(res, 500, { error: "internal error" });
}

function decideBatch(
  engine: PolicyEngine, payload: Record<string, any>, res: ServerResponse,
  trace: TraceSink | null, statePath: string | null,
  capabilities: readonly string[],
): void {
  const requests = payload.requests;
  if (!Array.isArray(requests) || requests.length === 0) {
    return send(res, 400, { error: '"requests" must be a non-empty array' });
  }
  if (requests.length > MAX_BATCH) {
    return send(res, 400, { error: `batch is limited to ${MAX_BATCH} requests` });
  }
  let prepared: Prepared[];
  try {
    prepared = requests.map((item) => prepare(item, engine));
  } catch (err) {
    return sendRequestError(res, engine, err);
  }
  try {
    const decisions = prepared.map((row) => decideOne(engine, row, trace, statePath));
    return send(res, 200, { decisions }, { [CAPABILITY_HEADER]: capabilities.join(",") });
  } catch (err) {
    // No partial response; accepted prefix operations may have updated state.
    return sendDecisionError(res, engine, err);
  }
}

function validateAffinityMode(host: string, token: string | null | undefined, identity: IdentityConfig,
  stateConfigured: boolean, statelessOutcomes: boolean): void {
  if (!AFFINITY_LOOPBACK_HOSTS.has(host)) throw new Error("authoritative affinity v2 requires literal loopback host");
  if (typeof token !== "string" || token.length < 1 || token.length > 512 || /[^!-~]/.test(token)) {
    throw new Error("authoritative affinity v2 requires a bearer token");
  }
  if (identity.scheme !== CANONICAL_V2) throw new Error("authoritative affinity v2 requires canonical-v2 operator identity");
  if (stateConfigured || statelessOutcomes) throw new Error("authoritative affinity v2 forbids --state and --outcomes-v2");
}

function prepareAffinity(payload: Record<string, any>, engine: PolicyEngine): Prepared {
  if (Object.keys(payload).some(key => !AFFINITY_REQUEST_KEYS.has(key))) throw new Error("invalid affinity plan");
  if (typeof payload.request_id !== "string" || payload.request_id.length < 1
      || payload.request_id.length > 128 || /[^A-Za-z0-9._:-]/.test(payload.request_id)
      || typeof payload.session_ref !== "string" || payload.session_ref.length !== 64
      || /[^0-9a-f]/.test(payload.session_ref)) throw new Error("invalid affinity plan");
  if (!isObject(payload.constraints) || !Object.hasOwn(payload.constraints,"allowed_pairs")
      || Object.keys(payload.constraints).some(key => !AFFINITY_CONSTRAINT_KEYS.has(key))) {
    throw new Error("invalid affinity plan");
  }
  if (!Array.isArray(payload.messages) || payload.messages.some((m: unknown) => !isObject(m)
    || Object.keys(m).length !== 2 || !Object.hasOwn(m,"role") || !Object.hasOwn(m,"content")
    || typeof m.role !== "string" || !AFFINITY_ROLES.has(m.role))) throw new Error("invalid affinity plan");
  const prepared = prepare(payload, engine);
  if (prepared.request.constraints.allowedPairs === undefined) throw new Error("invalid affinity plan");
  return prepared;
}

function decideAffinity(
  engine: PolicyEngine, coordinator: AffinityOutcomeCoordinator, payload: Record<string, any>,
  res: ServerResponse, trace: TraceSink | null, capabilities: readonly string[],
): void {
  let request: RoutingRequest;
  try { request = prepareAffinity(payload,engine).request; }
  catch { return send(res, 400, {error:"invalid_plan"}); }
  if (!request.constraints.allowedPairs?.length) return send(res, 422, {error:"unroutable"});
  const rid: string = payload.request_id;
  const selected: {decision?: Decision} = {};
  try {
    const issued = coordinator.issue(OUTCOME_SCOPE, {
      session_ref: payload.session_ref, request_id: rid,
      prompt_fingerprint:request.promptFingerprint(), invalidators_hash:request.invalidatorsFingerprint(),
      select: ctx => {
        // The private re-HMACed sid is solely a scoring input, not a public
        // session reference. The provider scorer owns detached read-only logic.
        const scoped = RoutingRequest.fromPayload({...payload, session_id:ctx.session_key.slice(4)},engine.identity);
        const decision = engine.decideDetached(scoped,ctx.session);
        selected.decision = decision;
        return {
          planned:{model_id:decision.modelId,backend_id:decision.backendId},
          authorized_pairs:decision.candidates.map(c => ({model_id:c.modelId,backend_id:c.backendId})),
          workload:decision.workload, source:decision.workloadSource,
          confidence:decision.workloadConfidence, prefix_tokens:engine.estimatePrefixTokens(scoped),
        };
      },
    });
    if (!selected.decision) throw new Error("missing detached decision");
    const result = selected.decision.toPayload();
    delete result.sticky_key; delete result.session_key;
    if (trace) trace.write("outcome_plan", {
      mode:"authoritative_affinity_v2", request_id:rid, decision_id:issued.decision.decision_id,
      planned:issued.decision.planned, authorized_pair_count:issued.decision.authorized_pairs.length,
      reused_session:issued.reused_session, session_learning:true, learning_applied:false,
    });
    return send(res, 200, {...result,request_id:rid,decision_id:issued.decision.decision_id,
      reused_session:issued.reused_session,session_learning:true,learning_applied:false},
      {"X-Request-Id":rid,[CAPABILITY_HEADER]:capabilities.join(",")});
  } catch (err) {
    if (err instanceof OutcomeLedgerError) return send(res,err.status,{error:err.code});
    return send(res,422,{error:"unroutable"});
  }
}

function feedbackAffinity(
  coordinator: AffinityOutcomeCoordinator, payload: Record<string, any>, res: ServerResponse,
  trace: TraceSink | null, capabilities: readonly string[],
): void {
  try {
    const receipt=coordinator.record(OUTCOME_SCOPE,payload);
    if (trace && receipt.should_forward) trace.write("outcome", {
      ...receipt.event, mode:"authoritative_affinity_v2", planned:receipt.decision.planned,
      learning_applied:false,
    });
    return send(res,200,{...feedbackReceiptPayload(receipt),learning_applied:false},
      {[CAPABILITY_HEADER]:capabilities.join(",")});
  } catch (err) {
    if (err instanceof OutcomeLedgerError) return send(res,err.status,{error:err.code});
    return send(res,500,{error:"affinity_error"});
  }
}

function finalAffinity(
  coordinator: AffinityOutcomeCoordinator, payload: Record<string, any>, res: ServerResponse,
  trace: TraceSink | null, capabilities: readonly string[],
): void {
  try {
    const final=coordinator.finalize(OUTCOME_SCOPE,payload);
    const receipt=final.receipt, result=affinityFinalReceiptPayload(final);
    if (trace && receipt.should_forward) trace.write("outcome_final", {
      ...receipt.final, ...result, mode:"authoritative_affinity_v2",planned:receipt.decision.planned,
      ...(receipt.served_attempt ? {actual:receipt.served_attempt.actual,
        served_attempt_event_id:receipt.served_attempt.event_id} : {}),
    });
    // A final refers to an already recorded attempt; no repeated usage.
    return send(res,200,result,{[CAPABILITY_HEADER]:capabilities.join(",")});
  } catch(err) {
    if (err instanceof OutcomeLedgerError) return send(res,err.status,{error:err.code});
    return send(res,500,{error:"affinity_error"});
  }
}

function decideV2(
  engine: PolicyEngine, ledger: OutcomeLedger, payload: Record<string, any>,
  res: ServerResponse, trace: TraceSink | null, capabilities: readonly string[],
): void {
  if (["requests", "observed_usage", "scope"].some((key) => key in payload)) {
    return send(res, 400, { error: "invalid_plan" });
  }
  const rid = payload.request_id;
  if (typeof rid !== "string" || !rid.length || rid.length > 128
    || /[^A-Za-z0-9._:-]/.test(rid)) {
    return send(res, 400, { error: "invalid_plan" });
  }
  let prepared: Prepared;
  try {
    prepared = prepare(payload, engine);
    if (prepared.request.constraints.allowedPairs === undefined) {
      return send(res, 400, { error: "invalid_plan" });
    }
  } catch {
    return send(res, 400, { error: "invalid_plan" });
  }
  try {
    // Session-stateless prototype: a plan is not proof that this route ran.
    const decision = engine.decide(prepared.request, undefined, null, false);
    const planned = { model_id: decision.modelId, backend_id: decision.backendId };
    const issued = ledger.issue(OUTCOME_SCOPE, {
      request_id: rid, planned,
      authorized_pairs: decision.candidates.map((candidate) => ({
        model_id: candidate.modelId, backend_id: candidate.backendId,
      })),
    });
    if (trace) trace.write("outcome_plan", {
      request_id: rid, decision_id: issued.decision_id, planned,
      authorized_pair_count: issued.authorized_pairs.length, session_learning: false,
    });
    return send(res, 200, {
      ...decision.toPayload(), request_id: rid, decision_id: issued.decision_id,
      session_learning: false,
    }, {
      "X-Request-Id": rid, [CAPABILITY_HEADER]: capabilities.join(","),
    });
  } catch (err) {
    if (err instanceof OutcomeLedgerError) return send(res, err.status, { error: err.code });
    return send(res, 422, { error: "unroutable" });
  }
}

function feedbackV2(
  ledger: OutcomeLedger, payload: Record<string, any>, res: ServerResponse,
  trace: TraceSink | null, capabilities: readonly string[],
): void {
  try {
    const receipt = ledger.record(OUTCOME_SCOPE, payload);
    if (trace && receipt.should_forward) {
      trace.write("outcome", {
        ...receipt.event, planned: receipt.decision.planned, learning_applied: false,
      });
    }
    return send(res, 200, {
      ...feedbackReceiptPayload(receipt), learning_applied: false,
    }, { [CAPABILITY_HEADER]: capabilities.join(",") });
  } catch (err) {
    if (err instanceof OutcomeLedgerError) return send(res, err.status, { error: err.code });
    return send(res, 500, { error: "outcome_error" });
  }
}

function feedbackFinalV2(
  ledger: OutcomeLedger, payload: Record<string, any>, res: ServerResponse,
  trace: TraceSink | null, capabilities: readonly string[],
): void {
  try {
    const receipt = ledger.finalize(OUTCOME_SCOPE, payload);
    if (trace && receipt.should_forward) {
      // The winner's normalized usage is already in its attempt record. This
      // terminal request record refers to it without counting it again.
      trace.write("outcome_final", {
        ...receipt.final, planned: receipt.decision.planned, learning_applied: false,
        ...(receipt.served_attempt ? {
          actual: receipt.served_attempt.actual,
          served_attempt_event_id: receipt.served_attempt.event_id,
        } : {}),
      });
    }
    return send(res, 200, {
      ...finalReceiptPayload(receipt), learning_applied: false,
    }, { [CAPABILITY_HEADER]: capabilities.join(",") });
  } catch (err) {
    if (err instanceof OutcomeLedgerError) return send(res, err.status, { error: err.code });
    return send(res, 500, { error: "outcome_error" });
  }
}

export function createDecideServer(options: {
  host?: string;
  port?: number;
  token?: string | null;
  qualityModelPath?: string | null;
  fleetConfigPath?: string | null;
  statePath?: string | null;
  tracePath?: string | null;
  traceMaxBytes?: number;
  traceMaxFiles?: number;
  traceSampleRate?: number;
  traceRedact?: boolean;
  engine?: PolicyEngine;
  identity?: IdentityConfig;
  maxConnections?: number;
  readTimeoutS?: number;
  outcomeLedger?: OutcomeLedger | null;
  affinityOptions?: AffinityCoordinatorOptions | null;
} = {}): Sidecar {
  const host = options.host ?? "127.0.0.1";
  const maxConnections = options.maxConnections ?? MAX_CONNECTIONS;
  const readTimeoutS = options.readTimeoutS ?? DEFAULT_READ_TIMEOUT_S;
  if (!Number.isSafeInteger(maxConnections) || maxConnections < 1 || maxConnections > 65536) {
    throw new Error("max_connections must be an integer between 1 and 65536");
  }
  if (!Number.isFinite(readTimeoutS) || readTimeoutS < .05 || readTimeoutS > 3600) {
    throw new Error("read_timeout_s must be a number between 0.05 and 3600");
  }
  const readTimeoutMs = Math.ceil(readTimeoutS * 1000);
  const outcomeLedger = options.outcomeLedger ?? null;
  let affinityCoordinator: AffinityOutcomeCoordinator | null = null;
  if (options.affinityOptions != null) {
    validateAffinityMode(host, options.token, options.identity ?? DEFAULT_IDENTITY,
      options.statePath != null, outcomeLedger !== null);
    if (options.engine) throw new Error("authoritative affinity v2 requires a fresh decision engine");
    affinityCoordinator = new AffinityOutcomeCoordinator(OUTCOME_SCOPE,options.affinityOptions);
  }
  if (outcomeLedger && !options.token) {
    throw new Error("outcomes v2 requires an authenticated gateway token");
  }

  const qualityModel = options.qualityModelPath
    ? QualityModel.fromJson(JSON.parse(readFileSync(options.qualityModelPath, "utf8")))
    : null;
  if (options.engine && options.fleetConfigPath != null) {
    throw new Error("choose either an explicit engine or fleetConfigPath, not both");
  }
  if (options.engine && options.identity !== undefined) {
    throw new Error("choose either an explicit engine or identity configuration, not both");
  }
  const engine = options.engine ?? buildEngine(qualityModel, undefined, options.fleetConfigPath, options.identity);
  const capabilities = [...CAPABILITIES, ...(outcomeLedger ? ["outcomes_v2", "outcomes_final_v2"] : []),
    ...(engine.identity.scheme === CANONICAL_V2 ? ["canonical_identity_v2"] : []),
    ...(affinityCoordinator ? ["authoritative_affinity_v2"] : [])];
  const trace = options.tracePath
    ? new TraceSink(options.tracePath, options.traceMaxBytes
      ?? DEFAULT_TRACE_MAX_BYTES, options.traceMaxFiles ?? DEFAULT_TRACE_MAX_FILES,
      options.traceSampleRate ?? 1, options.traceRedact ?? false)
    : null;

  let sidecar: Sidecar; // declared before the handler closes over it
  const handler = async (req: IncomingMessage, res: ServerResponse) => {
    // Programmatic server users can choose listen() separately from options.
    // Deny all nonliteral-loopback sockets even if they bypassed startup.
    if (affinityCoordinator && (!AFFINITY_LOOPBACK_HOSTS.has(req.socket.localAddress ?? "")
        || !AFFINITY_LOOPBACK_HOSTS.has(req.socket.remoteAddress ?? ""))) {
      req.socket.destroy(); return;
    }
    if (options.token) {
      const got = String(req.headers.authorization ?? "");
      // Constant-time comparison via sha256 digests: a plain `!==` leaks the
      // token one byte-timing at a time — the same authz class LiteLLM was
      // burned on. Hashing equalizes length before timingSafeEqual.
      const want = createHash("sha256").update(`Bearer ${options.token}`).digest();
      const have = createHash("sha256").update(got).digest();
      if (!timingSafeEqual(want, have)) {
        return send(res, 401, { error: "unauthorized" });
      }
    }
    const path = (req.url ?? "").split("?")[0];
    if (req.method === "GET" && path === "/healthz") {
      return send(res, 200, {
        ok: true,
        engine: "llmrouter",
        version: VERSION,
        models: engine.prices.size,
        backends: engine.backends.size,
        capabilities,
      });
    }
    if (!affinityCoordinator && req.method === "GET" && path === "/stats") {
      return send(res, 200, liveStats(engine));
    }
    if (!affinityCoordinator && req.method === "GET" && path === "/metrics") {
      // Prometheus scrape endpoint — the same metric names as the Python
      // sidecar, from the same snapshot shape.
      const body = metricsText(liveStats(engine));
      res.writeHead(200, { "content-type": "text/plain; version=0.0.4" });
      return void res.end(body);
    }
    if (!affinityCoordinator && req.method === "GET" && path === "/ui") {
      // Live dashboard: server-rendered from the live snapshot, meta-refresh
      // 5s, zero JS. Same bearer gate as every other route.
      const body = renderLiveHtml(liveStats(engine));
      res.writeHead(200, { "content-type": "text/html; charset=utf-8" });
      return void res.end(body);
    }
    const allowed = affinityCoordinator ? AFFINITY_PATHS.has(path)
      : path === "/decide" || (outcomeLedger !== null && STRICT_V2_PATHS.has(path));
    if (req.method === "POST" && allowed) {
      let payload: Record<string, any>;
      try {
        const strictV2 = STRICT_V2_PATHS.has(path) || AFFINITY_PATHS.has(path)
          || (path === "/decide" && engine.identity.scheme === CANONICAL_V2);
        const text = await readBody(req);
        // Match the common HTTP nesting bound before allocating the JSON tree,
        // including when using the legacy duplicate-key/numeric parser rules.
        checkJsonDepth(text);
        payload = JSON.parse(text);
        // JSON.parse has already checked syntax, but silently accepts
        // duplicate keys. Reuse our strict raw-key scanner before any v2
        // plan, ledger, or trace operation. Preserve legacy v1 semantics.
        if (strictV2) rejectDuplicateKeys(text);
        validateUnicode(payload, strictV2);
        if (typeof payload !== "object" || payload === null || Array.isArray(payload)) {
          throw new Error("body must be a JSON object");
        }
      } catch {
        if (req.aborted || res.destroyed || res.writableEnded) return;
        // Never echo the parser's input snippets or keep a malformed/oversize
        // request alive on a reusable gateway connection.
        req.resume();
        return send(res, 400, { error: "invalid JSON or request body" }, { connection: "close" });
      }
      if (affinityCoordinator) {
        if (path === "/decide/v2/affinity") return decideAffinity(engine,affinityCoordinator,payload,res,trace,capabilities);
        if (path === "/feedback/v2/affinity") return feedbackAffinity(affinityCoordinator,payload,res,trace,capabilities);
        if (path === "/feedback/v2/affinity/final") return finalAffinity(affinityCoordinator,payload,res,trace,capabilities);
        return send(res,404,{error:"not found"});
      }
      if (outcomeLedger && path === "/decide/v2") {
        return decideV2(engine, outcomeLedger, payload, res, trace, capabilities);
      }
      if (outcomeLedger && path === "/feedback/v2") {
        return feedbackV2(outcomeLedger, payload, res, trace, capabilities);
      }
      if (outcomeLedger && path === "/feedback/v2/final") {
        return feedbackFinalV2(outcomeLedger, payload, res, trace, capabilities);
      }
      if (path !== "/decide") return send(res, 404, { error: "not found" });
      // Batch form: {"requests": [...]} -> {"decisions": [...]} — one
      // round-trip for gateways scoring a fan-out. Single-request form is
      // unchanged, so existing gateway clients keep working.
      if ("requests" in payload) {
        return decideBatch(engine, payload, res, trace, sidecar.statePath, capabilities);
      }

      let prepared: Prepared;
      try {
        prepared = prepare(payload, engine);
      } catch (err) {
        return sendRequestError(res, engine, err);
      }
      try {
        const decision = decideOne(engine, prepared, trace, sidecar.statePath);
        return send(res, 200, decision, {
          [CAPABILITY_HEADER]: capabilities.join(","),
          ...(prepared.requestId !== null ? { "X-Request-Id": prepared.requestId } : {}),
        });
      } catch (err) {
        return sendDecisionError(res, engine, err);
      }
    }
    return send(res, 404, { error: "not found" });
  };

  // Bifrost CVE-2026-90898 / LiteLLM `sk-1234` class: refuse a non-loopback
  // bind without a token — an unauthenticated decide-sidecar on an exposed
  // interface is an open routing API.
  const loopback = ["127.0.0.1", "localhost", "::1"];
  if (!loopback.includes(host) && !options.token) {
    throw new Error(
      `refusing to bind ${host} without a token: pass token (or bind 127.0.0.1)`,
    );
  }
  const server = createServer({
    headersTimeout: readTimeoutMs,
    requestTimeout: readTimeoutMs,
    // Node's default checks every 30 seconds, which would defeat a small
    // configured request deadline. Keep checks bounded and more frequent.
    connectionsCheckingInterval: Math.max(25, Math.min(1000, Math.ceil(readTimeoutMs / 2))),
  }, handler);
  if (affinityCoordinator) {
    // Fail closed even if a programmatic caller uses .listen() with a
    // different host than the validated options. Check the actual bind.
    server.prependListener("listening", () => {
      const bound = server.address();
      if (!bound || typeof bound === "string" || !AFFINITY_LOOPBACK_HOSTS.has(bound.address)) {
        server.close();
        server.emit("error", new Error("authoritative affinity v2 requires literal loopback bind"));
      }
    });
  }
  // Shed excess sockets before parsing and close idle/slow readers. Node's
  // header/request timeouts also cover clients dripping bytes below idle TTL.
  server.maxConnections = maxConnections;
  server.setTimeout(readTimeoutMs, (sock) => sock.destroy());
  sidecar = {
    server, engine,
    statePath: options.statePath ?? null,
    trace,
  };
  if (options.statePath) {
    loadSnapshotFile(options.statePath, engine);
  }
  return sidecar;
}

// --------------------------------------------------------------------------- //
// Durable state (atomic: tmp + rename)
// --------------------------------------------------------------------------- //
// Paths are exclusively owned by a single engine instance. Remember only
// paths successfully validated by that engine, never a process-global scheme.
const validatedStatePaths = new WeakMap<PolicyEngine, Set<string>>();

function decodeSnapshotFile(path: string, engine: PolicyEngine): Snapshot {
  const bytes = readFileSync(path); // preserve ENOENT for first boot
  try {
    const canonical = engine.identity.scheme === CANONICAL_V2;
    // Keep legacy's normal decoding; canonical mode rejects replacement
    // characters and retains an unexpected BOM so JSON.parse fails closed.
    const text = canonical ? new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(bytes)
      : bytes.toString("utf8");
    const snap: unknown = JSON.parse(text);
    if (!isObject(snap)) throw new Error("invalid snapshot object");
    // Check before either scheme trusts JSON.parse's last-wins envelope.
    rejectDuplicateKeys(text);
    if (canonical) validateUnicode(snap, true);
    return snap as Snapshot;
  } catch {
    throw new Error("invalid state snapshot JSON");
  }
}
function markStatePath(engine: PolicyEngine, path: string): void {
  let paths = validatedStatePaths.get(engine);
  if (!paths) { paths = new Set(); validatedStatePaths.set(engine, paths); }
  paths.add(path);
}

export function saveSnapshotFile(path: string, engine: PolicyEngine): void {
  if (!validatedStatePaths.get(engine)?.has(path)) {
    try {
      validateSnapshotIdentity(engine, decodeSnapshotFile(path, engine));
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
    }
  }
  const snap = takeSnapshot(engine);
  if (engine.identity.scheme === CANONICAL_V2) validateUnicode(snap, true);
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, JSON.stringify(snap, null, 1));
  renameSync(tmp, path);
  markStatePath(engine, path);
}

export function loadSnapshotFile(path: string, engine: PolicyEngine): boolean {
  try {
    const snap = decodeSnapshotFile(path, engine);
    restoreSnapshot(engine, snap);
    markStatePath(engine, path);
    return true;
  } catch (err) {
    if ((err as NodeJS.ErrnoException).code === "ENOENT") return false; // first boot
    throw err;
  }
}

// --------------------------------------------------------------------------- //
export function serveMain(argv: string[]): number {
  const get = (flag: string): string | undefined => {
    const i = argv.indexOf(`--${flag}`);
    if (i < 0 || i + 1 >= argv.length || argv[i + 1].startsWith("--")) return undefined;
    return argv[i + 1];
  };
  const host = get("host") ?? "127.0.0.1";
  const port = Number(get("port") ?? 8787);
  const fleetFlags = argv.filter(arg => arg === "--fleet-config");
  const fleetConfigPath = get("fleet-config");
  if (fleetFlags.length > 1 || (fleetFlags.length === 1 &&
      (!fleetConfigPath || fleetConfigPath.startsWith("--")))) {
    throw new Error("--fleet-config requires one JSON file");
  }
  const numericOption = (flag: string, fallback: number): number => {
    const value = get(flag);
    if (argv.includes(`--${flag}`) && value === undefined) {
      throw new Error(`missing value for --${flag}`);
    }
    return Number(value ?? fallback);
  };
  for (const flag of ["identity-scheme", "identity-namespace"]) {
    const count = argv.filter(value => value === "--" + flag).length;
    if (count > 1 || (count === 1 && get(flag) === undefined)) {
      throw new Error(`--${flag} requires exactly one value`);
    }
  }
  const identity = identityConfig(get("identity-scheme"), get("identity-namespace") ?? null);
  const affinitySwitches = argv.filter(arg => arg === "--authoritative-affinity-v2" || arg.startsWith("--authoritative-affinity-v2="));
  if (affinitySwitches.length > 1 || (affinitySwitches.length === 1 && affinitySwitches[0] !== "--authoritative-affinity-v2")) {
    throw new Error("--authoritative-affinity-v2 is a single standalone flag");
  }
  const affinityEnabled = affinitySwitches.length === 1;
  const affinityFlags = Object.keys(AFFINITY_DEFAULTS).map(name => "--affinity-" + name.replaceAll("_","-"));
  let affinityOptions: AffinityCoordinatorOptions | null = null;
  if (affinityEnabled) {
    // No ignored or ambiguously parsed private-mode options. In particular,
    // a present --state flag (even empty or = form) must never load a file.
    const stateConfigured = argv.some(arg => arg === "--state" || arg.startsWith("--state="));
    const statelessOutcomes = argv.some(arg => arg === "--outcomes-v2" || arg.startsWith("--outcomes-v2="));
    validateAffinityMode(host,get("token"),identity,stateConfigured,statelessOutcomes);
    const values = new Set(["--host","--port","--token","--quality-model","--fleet-config","--trace",
      "--trace-max-mb","--trace-files","--trace-sample","--max-connections","--read-timeout-s",
      "--identity-scheme","--identity-namespace", ...affinityFlags]);
    const switches = new Set(["--authoritative-affinity-v2","--trace-redact","--verbose"]);
    const seen = new Set<string>();
    for (let i=0; i<argv.length; i++) {
      const arg=argv[i];
      if (seen.has(arg)) throw new Error("duplicate private affinity CLI option");
      seen.add(arg);
      if (switches.has(arg)) continue;
      if (!values.has(arg) || i+1 >= argv.length || argv[i+1].startsWith("--")) {
        throw new Error("invalid private affinity CLI option");
      }
      i++;
    }
    affinityOptions = Object.fromEntries(Object.entries(AFFINITY_DEFAULTS).map(([name, fallback]) =>
      [name,numericOption("affinity-"+name.replaceAll("_","-"),fallback)]));
  } else if (argv.some(arg => arg.startsWith("--affinity-"))) {
    throw new Error("affinity bounds require --authoritative-affinity-v2");
  }
  const outcomeLedger = argv.includes("--outcomes-v2") ? new OutcomeLedger({
    ttl_s: numericOption("outcomes-ttl-s", 3600),
    max_decisions: numericOption("outcomes-max-decisions", 1024),
    max_pairs: numericOption("outcomes-max-pairs", 64),
    max_attempts: numericOption("outcomes-max-attempts", 16),
  }) : null;
  const sc = createDecideServer({
    host,
    outcomeLedger,
    affinityOptions,
    identity,
    maxConnections: numericOption("max-connections", MAX_CONNECTIONS),
    readTimeoutS: numericOption("read-timeout-s", DEFAULT_READ_TIMEOUT_S),
    token: get("token") ?? null,
    qualityModelPath: get("quality-model") ?? null,
    fleetConfigPath: fleetConfigPath ?? null,
    statePath: get("state") ?? null,
    tracePath: get("trace") ?? null,
    traceMaxBytes: get("trace-max-mb")
      ? Math.round(Number(get("trace-max-mb")) * 1024 * 1024) : undefined,
    traceMaxFiles: get("trace-files") ? Number(get("trace-files")) : undefined,
    traceSampleRate: get("trace-sample") ? Number(get("trace-sample")) : undefined,
    traceRedact: argv.includes("--trace-redact"),
  });
  sc.server.listen(port, host, () => {
    console.log(
      `llmrouter decide-sidecar on http://${host === "::1" ? "[::1]" : host}:${port}  ` +
        (affinityEnabled ? "(POST /decide/v2/affinity, /feedback/v2/affinity, /feedback/v2/affinity/final; GET /healthz; process-local)"
          : "(POST /decide, GET /stats, GET /metrics, GET /ui, GET /healthz)") +
        (get("token") ? "  [auth: bearer token required]" : "") +
        (get("trace") ? `  [trace: ${get("trace")}]` : "") +
        (outcomeLedger ? "  [outcomes v2: /decide/v2, /feedback/v2, /feedback/v2/final; stateless]" : ""),
    );
  });
  const stop = () => {
    if (sc.statePath) saveSnapshotFile(sc.statePath, sc.engine);
    sc.trace?.close();
    sc.server.close();
    process.exit(0);
  };
  process.on("SIGINT", stop);
  process.on("SIGTERM", stop);
  return 0;
}

// Direct execution: node dist/serve.js --port 8787
if (process.argv[1] && process.argv[1].endsWith("serve.js")) {
  serveMain(process.argv.slice(2));
}
