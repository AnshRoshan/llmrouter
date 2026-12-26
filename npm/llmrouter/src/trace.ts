/**
 * Decision trace — the JSONL flight recorder. Mirrors Python's
 * llmrouter/trace.py on the wire: same envelope (`schema`/`ts`/`event`) and
 * the same snake_case field names, so one parser reads traces from either
 * runtime and the feedback rows are directly trainable by `llmrouter train`.
 *
 * STORAGE: size-based rotation with a gzipped history (trace.1.jsonl.gz …),
 * oldest dropped at maxFiles — the same layout the Python sink writes, so one
 * inspector reads traces from either runtime. Sampling applies to decision
 * events only (usage/feedback are always recorded).
 *
 * The one rule that shapes the API: observability must never break routing.
 * A failing sink disables itself after one stderr warning.
 */
import { appendFileSync, existsSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { gzipSync } from "node:zlib";
import { createHash } from "node:crypto";
import type { Decision, RoutingRequest } from "./types.js";

export const TRACE_FORMAT = "llmrouter-trace-v1";
export const GATEWAY_EXPLANATION_FORMAT = "llmrouter-gateway-explanation-v1";
export const DEFAULT_MAX_BYTES = 32 * 1024 * 1024;
export const DEFAULT_MAX_FILES = 10;

export class TraceSink {
  private disabled = false;
  private warned = false;
  private bytes = 0;
  private seenDecisions = 0;
  private pending: Record<string, unknown> = {};

  constructor(
    public readonly path: string,
    public readonly maxBytes: number = DEFAULT_MAX_BYTES,
    public readonly maxFiles: number = DEFAULT_MAX_FILES,
    public readonly sampleRate: number = 1,
    public readonly redact = false,
  ) {
    this.maxBytes = Math.max(1024, Math.floor(this.maxBytes));
    this.maxFiles = Math.max(1, Math.floor(this.maxFiles));
    this.sampleRate = Math.max(1, Math.floor(this.sampleRate));
  }

  /** Merge fields into the NEXT attempted event, even if it is sampled out.
   * This is only for synchronous use; prefer explicit correlation fields in
   * write() when calls may overlap asynchronously. Clear in a finally block
   * if the operation can fail before writing its intended event. */
  annotate(fields: Record<string, unknown>): void {
    Object.assign(this.pending, fields);
  }

  /** Discard any unconsumed annotation. */
  clearAnnotation(): void {
    this.pending = {};
  }

  write(event: string, fields: Record<string, unknown>): void {
    const pending = this.pending;
    this.clearAnnotation();
    if (this.disabled) return;
    if (event === "decision" && this.sampleRate > 1) {
      this.seenDecisions += 1;
      if ((this.seenDecisions - 1) % this.sampleRate !== 0) return;
    }
    const row: Record<string, unknown> = {
      schema: TRACE_FORMAT,
      ts: new Date().toISOString(),
      event,
      ...pending,
      ...fields,
    };
    if (this.redact && typeof row.text === "string") {
      row.text = createHash("sha256").update(row.text).digest("hex").slice(0, 16);
    }
    try {
      if (this.bytes >= this.maxBytes) this.rotate();
      const line = JSON.stringify(row) + "\n";
      appendFileSync(this.path, line, "utf8");
      this.bytes = existsSync(this.path) ? statSync(this.path).size : 0;
    } catch (err) {
      this.disable(`trace sink ${this.path} failed (${err}); tracing disabled`);
    }
  }

  /** Close the active segment, gzip it into slot 1, shift the history.
   * renameSync both moves and overwrites, so the oldest segment past
   * maxFiles is dropped by the shift itself. */
  private rotate(): void {
    if (!existsSync(this.path) || statSync(this.path).size === 0) return;
    const segment = (i: number): string =>
      this.path.endsWith(".jsonl")
        ? `${this.path.slice(0, -6)}.${i}.jsonl.gz`
        : `${this.path}.${i}.gz`;
    for (let i = this.maxFiles - 1; i >= 1; i--) {
      const src = segment(i);
      if (existsSync(src)) renameSync(src, segment(i + 1));
    }
    const raw = readRaw(this.path);
    const gz = gzipSync(raw);
    const dst = `${segment(1)}.tmp`;
    writeFileSync(dst, gz);
    renameSync(dst, segment(1));
    unlinkSync(this.path);
    this.bytes = 0;
  }

  private disable(message: string): void {
    this.disabled = true;
    if (!this.warned) {
      this.warned = true;
      console.error(`llmrouter: ${message}`);
    }
  }

  close(): void {
    // appendFileSync opens per write; nothing to flush.
  }
}

function readRaw(path: string): Buffer {
  // Small sync read just for rotation; active segments are bounded by maxBytes.
  return readFileSync(path);
}

/** The `decision` event body — snake_case, mirroring trace.py decisionFields
 * so a trace from either runtime parses identically. */
export function decisionFields(
  req: RoutingRequest,
  decision: Decision,
): Record<string, unknown> {
  const picked = decision.candidates.find(
    (candidate) => candidate.modelId === decision.modelId
      && candidate.backendId === decision.backendId,
  ) ?? null;
  return {
    model_id: decision.modelId,
    backend_id: decision.backendId,
    workload: String(decision.workload),
    workload_source: String(decision.workloadSource),
    workload_confidence: decision.workloadConfidence,
    sticky_key: decision.stickyKey,
    session_key: decision.sessionKey,
    is_first_turn: decision.isFirstTurn,
    reused_session: decision.reusedSession,
    switched: decision.switched,
    stranded: decision.stranded,
    ttl_by_segment: Object.fromEntries(
      [...decision.ttlBySegment].map(([k, v]) => [String(k), v]),
    ),
    picked: picked
      ? {
          score: picked.score,
          quality: picked.quality,
          cost_usd: picked.costUsd,
          latency_ms: picked.latencyMs,
          affinity: picked.affinity,
          switch_cost_usd: picked.switchCostUsd,
        }
      : null,
    n_candidates: decision.candidates.length,
    reasons: [...decision.reasons],
    text: req.firstUserText(),
    turn_index: req.turnIndex,
    client_id: req.clientId,
  };
}

/** The `usage` event body: provider counters plus the cost priced off the card
 * (null when no card is registered for the model). */
export function usageFields(
  sessionKey: string,
  modelId: string,
  usage: {
    inputTokens?: number;
    outputTokens?: number;
    cacheReadTokens?: number;
    cacheWriteTokens?: number;
    cacheMissTokens?: number;
    cacheWrite1hTokens?: number;
  },
  costUsd: number | null,
  correlation: { request_id?: string; backend_id?: string } = {},
): Record<string, unknown> {
  return {
    session_key: sessionKey,
    model_id: modelId,
    input_tokens: Number(usage.inputTokens ?? 0),
    output_tokens: Number(usage.outputTokens ?? 0),
    cache_read_tokens: Number(usage.cacheReadTokens ?? 0),
    cache_write_tokens: Number(usage.cacheWriteTokens ?? 0),
    ...(usage.cacheMissTokens != null ? { cache_miss_tokens: usage.cacheMissTokens } : {}),
    ...(usage.cacheWrite1hTokens != null ? { cache_write_1h_tokens: usage.cacheWrite1hTokens } : {}),
    cost_usd: costUsd,
    // Only callers who know the execution being reported can set these.
    ...(correlation.request_id !== undefined ? { request_id: correlation.request_id } : {}),
    ...(correlation.backend_id !== undefined ? { backend_id: correlation.backend_id } : {}),
  };
}

// Gateway-native logs are a different surface from the raw training trace.
// Never spread the response payload or arbitrary reasons into these logs.
const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9._:/@+~%-]{0,127}$/;
const WORKLOADS = ["agent", "chat", "rag", "batch", "code", "vision", "unknown"];
const WORKLOAD_SOURCES = ["explicit_tag", "agent_profile", "fingerprint",
  "structural", "classifier", "default"];
const TTL_SEGMENTS = ["tools", "system", "retrieved", "history", "user"];

function safeId(value: unknown): string | null {
  // Match the entire value, including rejecting any trailing line terminators.
  return typeof value === "string" && SAFE_ID.exec(value)?.[0] === value ? value : null;
}

function finite(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function choice(value: unknown, options: readonly string[]): string | null {
  return typeof value === "string" && options.includes(value) ? value : null;
}

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function candidateExplanation(row: Record<string, unknown> | null): Record<string, unknown> | null {
  if (row === null) return null;
  return {
    model_id: safeId(row.model_id),
    backend_id: safeId(row.backend_id),
    score: finite(row.score),
    estimated_quality: finite(row.quality),
    estimated_cost_usd: finite(row.cost_usd),
    estimated_latency_ms: finite(row.latency_ms),
    affinity: finite(row.affinity),
    estimated_switch_cost_usd: finite(row.switch_cost_usd),
  };
}

/** Project a /decide wire payload into a bounded, prompt-free routing log.
 * Same schema/allowlist as Python's gateway_explanation. IDs must identify
 * non-sensitive configured names or opaque request IDs; never credentials.
 * Unknown values are null, and cost/latency/quality are estimates, not bills.
 */
export function gatewayExplanation(
  value: unknown,
  requestId?: string,
): Record<string, unknown> {
  const payload = record(value) ? value : {};
  const modelId = payload.model_id, backendId = payload.backend_id;
  const validPair = typeof modelId === "string" && typeof backendId === "string";
  const rawCandidates = payload.candidates;
  const candidates = Array.isArray(rawCandidates) ? rawCandidates : [];
  let selected: Record<string, unknown> | null = null;
  let alternative: Record<string, unknown> | null = null;
  for (const candidate of candidates) {
    if (!record(candidate)) continue;
    const model = candidate.model_id, backend = candidate.backend_id;
    if (typeof model !== "string" || typeof backend !== "string") continue;
    if (validPair && model === modelId && backend === backendId) {
      selected ??= candidate;
    } else {
      alternative ??= candidate;
    }
    if (selected !== null && alternative !== null) break;
  }
  const ttls: Record<string, string> = {};
  if (record(payload.ttl_by_segment)) {
    for (const segment of TTL_SEGMENTS) {
      const ttl = choice(payload.ttl_by_segment[segment], ["5m", "1h"]);
      if (ttl !== null) ttls[segment] = ttl;
    }
  }
  const flag = (key: string): boolean | null =>
    typeof payload[key] === "boolean" ? payload[key] as boolean : null;
  return {
    schema: GATEWAY_EXPLANATION_FORMAT,
    request_id: safeId(requestId),
    model_id: safeId(modelId),
    backend_id: safeId(backendId),
    workload: choice(payload.workload, WORKLOADS),
    workload_source: choice(payload.workload_source, WORKLOAD_SOURCES),
    workload_confidence: finite(payload.workload_confidence),
    is_first_turn: flag("is_first_turn"),
    reused_session: flag("reused_session"),
    switched: flag("switched"),
    stranded: flag("stranded"),
    ttl_recommendation: ttls,
    candidate_count: Array.isArray(rawCandidates) ? rawCandidates.length : null,
    selected: candidateExplanation(selected),
    ranked_alternative: validPair ? candidateExplanation(alternative) : null,
  };
}
