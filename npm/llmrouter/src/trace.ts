/**
 * Decision trace — the JSONL flight recorder. Mirrors Python's
 * llmrouter/trace.py on the wire: same envelope (`schema`/`ts`/`event`) and
 * the same snake_case field names, so one parser reads traces from either
 * runtime and the feedback rows are directly trainable by `llmrouter train`.
 *
 * The one rule that shapes the API: observability must never break routing.
 * A failing sink disables itself after one stderr warning.
 */
import { appendFileSync } from "node:fs";
import type { Decision, RoutingRequest } from "./types.js";

export const TRACE_FORMAT = "llmrouter-trace-v1";

export class TraceSink {
  private disabled = false;
  private warned = false;

  constructor(public readonly path: string) {}

  write(event: string, fields: Record<string, unknown>): void {
    if (this.disabled) return;
    const row = {
      schema: TRACE_FORMAT,
      ts: new Date().toISOString(),
      event,
      ...fields,
    };
    try {
      appendFileSync(this.path, JSON.stringify(row) + "\n", "utf8");
    } catch (err) {
      this.disabled = true;
      if (!this.warned) {
        this.warned = true;
        console.error(
          `llmrouter: trace sink ${this.path} failed (${err}); tracing disabled`,
        );
      }
    }
  }

  close(): void {
    // appendFileSync opens per write; nothing to flush.
  }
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
