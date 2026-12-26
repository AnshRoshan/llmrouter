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
import { PolicyEngine, DEFAULT_CONFIG, type RouterConfig } from "./policy.js";
import { BackendRegistry, BackendSpec } from "./backends.js";
import { QualityModel } from "./learning.js";
import { PriceRegistry } from "./pricing.js";
import { loadFleet } from "./fleet_config.js";
import { WorkloadResolver } from "./signals.js";
import { restoreSnapshot, takeSnapshot, type Snapshot } from "./store.js";
import { decisionFields, TraceSink, usageFields } from "./trace.js";
import { DEFAULT_MAX_BYTES as DEFAULT_TRACE_MAX_BYTES } from "./trace.js";
import { DEFAULT_MAX_FILES as DEFAULT_TRACE_MAX_FILES } from "./trace.js";
import { metricsText, renderLiveHtml } from "./traceview.js";
import { DeploymentClass, RoutingRequest } from "./types.js";
import { VERSION } from "./version.js";

const MAX_BODY_BYTES = 10 * 1024 * 1024;
const MAX_BATCH = 256;
/** Simultaneous open connections before the server refuses new ones. */
const MAX_CONNECTIONS = 256;

export interface Sidecar {
  server: Server;
  engine: PolicyEngine;
  statePath: string | null;
  trace: TraceSink | null;
}

export function buildEngine(
  qualityModel: QualityModel | null = null, config?: RouterConfig,
  fleetConfigPath?: string | null,
): PolicyEngine {
  if (fleetConfigPath != null) {
    const { prices, backends } = loadFleet(fleetConfigPath);
    return new PolicyEngine(
      prices, backends, new WorkloadResolver(), config ?? DEFAULT_CONFIG,
      null, qualityModel,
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
    null, qualityModel,
  );
}

function readBody(req: IncomingMessage): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let size = 0;
    req.on("data", (c: Buffer) => {
      size += c.length;
      if (size > MAX_BODY_BYTES) {
        reject(new Error("body too large"));
        req.destroy();
        return;
      }
      chunks.push(c);
    });
    req.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
    req.on("error", reject);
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

/** The live telemetry snapshot in the Python stats() wire shape — one source
 * of truth for /stats, /metrics and /ui (snake_case, mirrored keys). */
function liveStats(engine: PolicyEngine): Record<string, unknown> {
  const backends: Record<string, unknown> = {};
  for (const h of engine.backends.allHealth()) {
    backends[h.backendId] = {
      in_flight: h.inFlight, error_rate: h.errorRate,
      ewma_latency_ms: h.ewmaLatencyMs,
      consecutive_failures: h.consecutiveFailures,
      circuit_open: h.openUntil ? 1 : 0,
    };
  }
  return {
    decisions: engine.decisionCount,
    estimated_cost_usd: 0, // priced usage accrues on the execution side (Python)
    misroutes: 0,
    sessions: engine.sessions.stats(),
    backends,
    fingerprints: engine.resolver.fingerprints.size,
    volatile_clients: engine.resolver.fingerprints.volatileClients(),
  };
}

function decideOne(
  engine: PolicyEngine, payload: Record<string, any>,
  trace: TraceSink | null = null,
): Record<string, unknown> {
  const decided = RoutingRequest.fromPayload(payload); // throws -> 400 upstream
  // Gateway correlation: an optional top-level request_id rides along on the
  // trace's decision event (same convention as the Python sidecar).
  const requestId = payload.request_id;
  if (trace && requestId) trace.annotate({ request_id: String(requestId) });
  // Fold the previous turn's provider counters in FIRST, so this decision
  // already sees the learned hit rate (same order as the Python sidecar).
  const usage = payload.observed_usage;
  if (usage) {
    const sess = engine.sessions.peek(decided.stickyKey());
    if (sess) {
      sess.recordUsage(
        Number(usage.cache_read_tokens ?? 0),
        Number(usage.cache_write_tokens ?? 0),
      );
      engine.sessions.put(sess);
      if (trace) {
        const card = engine.prices.get(sess.pinnedModel);
        const measured = card
          ? card.inputCost(Number(usage.input_tokens ?? 0))
            + card.cacheReadCost(Number(usage.cache_read_tokens ?? 0))
            + card.cacheWriteCost(Number(usage.cache_write_tokens ?? 0))
            + card.outputCost(Number(usage.output_tokens ?? 0))
          : null;
        trace.write("usage", usageFields(decided.stickyKey(), sess.pinnedModel, {
          inputTokens: Number(usage.input_tokens ?? 0),
          outputTokens: Number(usage.output_tokens ?? 0),
          cacheReadTokens: Number(usage.cache_read_tokens ?? 0),
          cacheWriteTokens: Number(usage.cache_write_tokens ?? 0),
        }, measured));
      }
    }
  }
  const decision = engine.decide(decided); // throws -> 422 upstream
  engine.recordDecision(decided, decision, usage ? {
    cacheReadTokens: Number(usage.cache_read_tokens ?? 0),
    cacheWriteTokens: Number(usage.cache_write_tokens ?? 0),
  } : undefined);
  if (trace) trace.write("decision", decisionFields(decided, decision));
  return decision.toPayload();
}

function decideBatch(
  engine: PolicyEngine, payload: Record<string, any>, res: ServerResponse,
  trace: TraceSink | null = null,
): void {
  const requests = payload.requests;
  if (!Array.isArray(requests) || requests.length === 0) {
    return send(res, 400, { error: '"requests" must be a non-empty array' });
  }
  if (requests.length > MAX_BATCH) {
    return send(res, 400, { error: `batch is limited to ${MAX_BATCH} requests` });
  }
  const decisions: Record<string, unknown>[] = [];
  try {
    for (const item of requests) {
      if (typeof item !== "object" || item === null || Array.isArray(item)) {
        return send(res, 400, { error: "batch items must be JSON objects" });
      }
      decisions.push(decideOne(engine, item, trace));
    }
  } catch (err) {
    // All-or-nothing: a batch is one scoring pass for the caller's fan-out,
    // so a dead fleet fails the batch rather than half-filling.
    const msg = err instanceof Error ? err.message : String(err);
    const status = /no price card|workload/i.test(msg) ? 400 : 422;
    return send(res, status, { error: msg });
  }
  return send(res, 200, { decisions });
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
  maxConnections?: number;
} = {}): Sidecar {
  const qualityModel = options.qualityModelPath
    ? QualityModel.fromJson(JSON.parse(readFileSync(options.qualityModelPath, "utf8")))
    : null;
  if (options.engine && options.fleetConfigPath != null) {
    throw new Error("choose either an explicit engine or fleetConfigPath, not both");
  }
  const engine = options.engine ?? buildEngine(qualityModel, undefined, options.fleetConfigPath);
  const trace = options.tracePath
    ? new TraceSink(options.tracePath, options.traceMaxBytes
      ?? DEFAULT_TRACE_MAX_BYTES, options.traceMaxFiles ?? DEFAULT_TRACE_MAX_FILES,
      options.traceSampleRate ?? 1, options.traceRedact ?? false)
    : null;

  let sidecar: Sidecar; // declared before the handler closes over it
  const handler = async (req: IncomingMessage, res: ServerResponse) => {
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
      });
    }
    if (req.method === "GET" && path === "/stats") {
      return send(res, 200, liveStats(engine));
    }
    if (req.method === "GET" && path === "/metrics") {
      // Prometheus scrape endpoint — the same metric names as the Python
      // sidecar, from the same snapshot shape.
      const body = metricsText(liveStats(engine));
      res.writeHead(200, { "content-type": "text/plain; version=0.0.4" });
      return void res.end(body);
    }
    if (req.method === "GET" && path === "/ui") {
      // Live dashboard: server-rendered from the live snapshot, meta-refresh
      // 5s, zero JS. Same bearer gate as every other route.
      const body = renderLiveHtml(liveStats(engine));
      res.writeHead(200, { "content-type": "text/html; charset=utf-8" });
      return void res.end(body);
    }
    if (req.method === "POST" && path === "/decide") {
      let payload: Record<string, any>;
      try {
        payload = JSON.parse(await readBody(req));
        if (typeof payload !== "object" || payload === null || Array.isArray(payload)) {
          throw new Error("body must be a JSON object");
        }
      } catch (err) {
        return send(res, 400, {
          error: `invalid JSON: ${err instanceof Error ? err.message : err}`,
        });
      }
      // Batch form: {"requests": [...]} -> {"decisions": [...]} — one
      // round-trip for gateways scoring a fan-out. Single-request form is
      // unchanged, so existing gateway clients keep working.
      if (Array.isArray(payload.requests)) {
        return decideBatch(engine, payload, res, trace);
      }

      let decided: RoutingRequest;
      try {
        decided = RoutingRequest.fromPayload(payload);
      } catch (err) {
        return send(res, 400, { error: err instanceof Error ? err.message : err });
      }
      // Gateway correlation: an optional top-level request_id rides along on
      // the trace's decision event and comes back as X-Request-Id.
      const requestId = typeof payload.request_id === "string"
        || typeof payload.request_id === "number"
        ? String(payload.request_id) : null;
      // Fold the previous turn's provider counters in FIRST, so this decision
      // already sees the learned hit rate (same order as the Python sidecar).
      const usage = payload.observed_usage;
      if (usage) {
        const sess = engine.sessions.peek(decided.stickyKey());
        if (sess) {
          sess.recordUsage(
            Number(usage.cache_read_tokens ?? 0),
            Number(usage.cache_write_tokens ?? 0),
          );
          engine.sessions.put(sess);
          if (trace) {
            const card = engine.prices.get(sess.pinnedModel);
            const measured = card
              ? card.inputCost(Number(usage.input_tokens ?? 0))
                + card.cacheReadCost(Number(usage.cache_read_tokens ?? 0))
                + card.cacheWriteCost(Number(usage.cache_write_tokens ?? 0))
                + card.outputCost(Number(usage.output_tokens ?? 0))
              : null;
            trace.write("usage", usageFields(
              decided.stickyKey(), sess.pinnedModel, {
                inputTokens: Number(usage.input_tokens ?? 0),
                outputTokens: Number(usage.output_tokens ?? 0),
                cacheReadTokens: Number(usage.cache_read_tokens ?? 0),
                cacheWriteTokens: Number(usage.cache_write_tokens ?? 0),
              }, measured));
          }
        }
      }
      try {
        if (trace && requestId) trace.annotate({ request_id: requestId });
        const decision = engine.decide(decided);
        engine.recordDecision(decided, decision, usage ? {
          cacheReadTokens: Number(usage.cache_read_tokens ?? 0),
          cacheWriteTokens: Number(usage.cache_write_tokens ?? 0),
        } : undefined);
        if (trace) trace.write("decision", decisionFields(decided, decision));
        if (sidecar?.statePath) {
          saveSnapshotFile(sidecar.statePath, sidecar.engine);
        }
        return send(res, 200, decision.toPayload(),
          requestId ? { "X-Request-Id": requestId } : {});
      } catch (err) {
        return send(res, 422, {
          error: err instanceof Error ? err.message : String(err),
        });
      }
    }
    return send(res, 404, { error: "not found" });
  };

  // Bifrost CVE-2026-90898 / LiteLLM `sk-1234` class: refuse a non-loopback
  // bind without a token — an unauthenticated decide-sidecar on an exposed
  // interface is an open routing API.
  const host = options.host ?? "127.0.0.1";
  const loopback = ["127.0.0.1", "localhost", "::1"];
  if (!loopback.includes(host) && !options.token) {
    throw new Error(
      `refusing to bind ${host} without a token: pass token (or bind 127.0.0.1)`,
    );
  }
  const server = createServer(handler);
  // Resource-exhaustion guard: shed connections past the cap instead of
  // queueing them (the gateway retries us, not waits).
  server.maxConnections = options.maxConnections ?? MAX_CONNECTIONS;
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
export function saveSnapshotFile(path: string, engine: PolicyEngine): void {
  const tmp = `${path}.tmp`;
  writeFileSync(tmp, JSON.stringify(takeSnapshot(engine), null, 1));
  renameSync(tmp, path);
}

export function loadSnapshotFile(path: string, engine: PolicyEngine): boolean {
  try {
    const snap = JSON.parse(readFileSync(path, "utf8")) as Snapshot;
    restoreSnapshot(engine, snap);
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
    return i >= 0 && i + 1 < argv.length ? argv[i + 1] : undefined;
  };
  const host = get("host") ?? "127.0.0.1";
  const port = Number(get("port") ?? 8787);
  const fleetFlags = argv.filter(arg => arg === "--fleet-config");
  const fleetConfigPath = get("fleet-config");
  if (fleetFlags.length > 1 || (fleetFlags.length === 1 &&
      (!fleetConfigPath || fleetConfigPath.startsWith("--")))) {
    throw new Error("--fleet-config requires one JSON file");
  }
  const sc = createDecideServer({
    host,
    token: get("token") ?? null,
    qualityModelPath: get("quality-model") ?? null,
    fleetConfigPath: fleetConfigPath ?? null,
    statePath: get("state") ?? null,
    tracePath: get("trace") ?? null,
    traceMaxBytes: get("trace-max-mb")
      ? Math.round(Number(get("trace-max-mb")) * 1024 * 1024) : undefined,
    traceMaxFiles: get("trace-files") ? Number(get("trace-files")) : undefined,
    traceSampleRate: get("trace-sample") ? Number(get("trace-sample")) : undefined,
    traceRedact: get("trace-redact") !== undefined,
  });
  sc.server.listen(port, host, () => {
    console.log(
      `llmrouter decide-sidecar on http://${host}:${port}  ` +
        `(POST /decide, GET /stats, GET /metrics, GET /ui, GET /healthz)` +
        (get("token") ? "  [auth: bearer token required]" : "") +
        (get("trace") ? `  [trace: ${get("trace")}]` : ""),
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
