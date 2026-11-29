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
import { appendFileSync, closeSync, existsSync, openSync, readFileSync, renameSync, statSync, unlinkSync, writeFileSync } from "node:fs";
import { gzipSync } from "node:zlib";
import { createHash } from "node:crypto";
import type { Decision, RoutingRequest } from "./types.js";

export const TRACE_FORMAT = "llmrouter-trace-v1";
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

  /** Merge `fields` into the NEXT event written (e.g. the sidecar tags a
   * gateway `request_id` onto the decision it is about to cause). */
  annotate(fields: Record<string, unknown>): void {
    Object.assign(this.pending, fields);
  }

  write(event: string, fields: Record<string, unknown>): void {
    if (this.disabled) return;
    if (event === "decision" && this.sampleRate > 1) {
      this.seenDecisions += 1;
      if ((this.seenDecisions - 1) % this.sampleRate !== 0) return;
    }
    const row: Record<string, unknown> = {
      schema: TRACE_FORMAT,
      ts: new Date().toISOString(),
      event,
      ...this.pending,
      ...fields,
    };
    this.pending = {};
    if (this.redact && typeof row.text === "string") {
      row.text = createHash("sha256").update(row.text).digest("hex").slice(0, 16);
    }
    try {
      if (this.bytes >= this.maxBytes) this.rotate();
      const line = JSON.stringify(row) + "\n";
      const fh = openSync(this.path, "a");
      appendFileSync(fh, line, "utf8");
      closeSync(fh);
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
  const picked = decision.candidates[0] ?? null;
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
  },
  costUsd: number | null,
): Record<string, unknown> {
  return {
    session_key: sessionKey,
    model_id: modelId,
    input_tokens: Number(usage.inputTokens ?? 0),
    output_tokens: Number(usage.outputTokens ?? 0),
    cache_read_tokens: Number(usage.cacheReadTokens ?? 0),
    cache_write_tokens: Number(usage.cacheWriteTokens ?? 0),
    cost_usd: costUsd,
  };
}
