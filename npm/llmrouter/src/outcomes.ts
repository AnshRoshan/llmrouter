/**
 * Opt-in gateway outcome correlation (not an HTTP endpoint).
 * Mirrors Python's llmrouter.outcomes with a bounded, process-local ledger.
 * It never mutates routing/learning state or makes upstream calls.
 */
import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { performance } from "node:perf_hooks";

const MAX_SAFE_INTEGER = Number.MAX_SAFE_INTEGER;
const DEFAULT_TTL_S = 3600;
const DEFAULT_MAX_DECISIONS = 1024;
const DEFAULT_MAX_PAIRS = 64;
const DEFAULT_MAX_ATTEMPTS = 16;
const COUNTERS = ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"] as const;
const OPTIONAL_COUNTERS = ["cache_miss_tokens", "cache_write_1h_tokens"] as const;
const OUTCOMES = new Set(["succeeded", "failed", "cancelled"]);

export class OutcomeLedgerError extends Error {
  constructor(readonly status: number, readonly code: string) {
    super(code);
    this.name = "OutcomeLedgerError";
  }
}

const bad = (code = "invalid_feedback"): OutcomeLedgerError => new OutcomeLedgerError(400, code);

function shape(value: unknown, required: readonly string[],
               optional: readonly string[] = []): Record<string, unknown> {
  if (typeof value !== "object" || value === null || Array.isArray(value)
      || !required.every((key) => Object.hasOwn(value, key))
      || Object.keys(value).some((key) => !required.includes(key) && !optional.includes(key))) {
    throw bad();
  }
  return value as Record<string, unknown>;
}

function opaque(value: unknown): string {
  if (typeof value !== "string" || !value.length || value.length > 128
      || /[^A-Za-z0-9._:-]/.test(value)) {
    throw bad();
  }
  return value;
}

function routeName(value: unknown): string {
  if (typeof value !== "string" || !value.length || value.startsWith(" ") || value.endsWith(" ")
      || Buffer.byteLength(value, "utf8") > 256
      || /[\u0000-\u001f\u007f-\u009f\ud800-\udfff]/u.test(value)) {
    throw bad();
  }
  return value;
}

function nonNegative(value: unknown): number {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0
      || value > MAX_SAFE_INTEGER) throw bad();
  return value === 0 ? 0 : value;
}

function counter(value: unknown): number {
  const n = nonNegative(value);
  if (!Number.isSafeInteger(n)) throw bad();
  return n;
}

export interface RoutePair {
  readonly model_id: string;
  readonly backend_id: string;
}

function normalizePair(value: unknown): RoutePair {
  const obj = shape(value, ["model_id", "backend_id"]);
  return Object.freeze({ model_id: routeName(obj.model_id), backend_id: routeName(obj.backend_id) });
}

function pairKey(pair: RoutePair): string {
  return JSON.stringify([pair.model_id, pair.backend_id]);
}

export interface FeedbackUsage {
  readonly input_tokens: number;
  readonly output_tokens: number;
  readonly cache_read_tokens: number;
  readonly cache_write_tokens: number;
  readonly cache_miss_tokens?: number;
  readonly cache_write_1h_tokens?: number;
}

export function normalizeFeedbackUsage(payload: unknown): FeedbackUsage {
  const obj = shape(payload, COUNTERS, OPTIONAL_COUNTERS);
  const counts: Record<string, number> = {};
  for (const key of [...COUNTERS, ...OPTIONAL_COUNTERS]) {
    if (Object.hasOwn(obj, key)) counts[key] = counter(obj[key]);
  }
  const ordinary = counts.input_tokens;
  const reads = counts.cache_read_tokens;
  const writes = counts.cache_write_tokens;
  if (ordinary + reads + writes + counts.output_tokens > MAX_SAFE_INTEGER) throw bad();
  if (Object.hasOwn(counts, "cache_miss_tokens")
      && (counts.cache_miss_tokens < writes || counts.cache_miss_tokens > ordinary + writes)) {
    throw bad();
  }
  if (Object.hasOwn(counts, "cache_write_1h_tokens") && counts.cache_write_1h_tokens > writes) {
    throw bad();
  }
  return Object.freeze(counts) as unknown as FeedbackUsage;
}

export type FeedbackOutcome = "succeeded" | "failed" | "cancelled";

export interface FeedbackEvent {
  readonly request_id: string;
  readonly decision_id: string;
  readonly event_id: string;
  readonly attempt_id: string;
  readonly actual: RoutePair;
  readonly outcome: FeedbackOutcome;
  readonly usage?: FeedbackUsage;
  readonly latency_ms?: number;
}

export function normalizeFeedbackEvent(payload: unknown): FeedbackEvent {
  const obj = shape(payload,
    ["request_id", "decision_id", "event_id", "attempt_id", "actual", "outcome"],
    ["usage", "latency_ms"]);
  if (typeof obj.outcome !== "string" || !OUTCOMES.has(obj.outcome)) throw bad();
  // Fixed field order for the canonical replay comparison, independent of
  // the gateway's JSON key ordering.
  return Object.freeze({
    request_id: opaque(obj.request_id),
    decision_id: opaque(obj.decision_id),
    event_id: opaque(obj.event_id),
    attempt_id: opaque(obj.attempt_id),
    actual: normalizePair(obj.actual),
    outcome: obj.outcome as FeedbackOutcome,
    ...(Object.hasOwn(obj, "usage") ? { usage: normalizeFeedbackUsage(obj.usage) } : {}),
    ...(Object.hasOwn(obj, "latency_ms") ? { latency_ms: nonNegative(obj.latency_ms) } : {}),
  });
}

export interface IssuedDecision {
  readonly decision_id: string;
  readonly request_id: string;
  readonly planned: RoutePair;
  readonly authorized_pairs: readonly RoutePair[];
  readonly learning_ref?: string;
}

export interface FeedbackReceipt {
  readonly decision: IssuedDecision;
  readonly event: FeedbackEvent;
  readonly replayed: boolean;
  readonly should_forward: boolean;
}

export function feedbackReceiptPayload(receipt: FeedbackReceipt): { replayed: boolean } {
  return { replayed: receipt.replayed };
}

export interface FinalOutcome {
  readonly request_id: string;
  readonly decision_id: string;
  readonly final_event_id: string;
  readonly outcome: FeedbackOutcome;
  readonly served_attempt_id?: string;
}

export function normalizeFinalOutcome(payload: unknown): FinalOutcome {
  try {
    const obj = shape(payload, ["request_id", "decision_id", "final_event_id", "outcome"],
                      ["served_attempt_id"]);
    if (typeof obj.outcome !== "string" || !OUTCOMES.has(obj.outcome)
        || Object.hasOwn(obj, "served_attempt_id") !== (obj.outcome === "succeeded")) {
      throw bad();
    }
    return Object.freeze({
      request_id: opaque(obj.request_id),
      decision_id: opaque(obj.decision_id),
      final_event_id: opaque(obj.final_event_id),
      outcome: obj.outcome as FeedbackOutcome,
      ...(Object.hasOwn(obj, "served_attempt_id") ? { served_attempt_id: opaque(obj.served_attempt_id) } : {}),
    });
  } catch (error) {
    if (error instanceof OutcomeLedgerError) throw bad("invalid_finalization");
    throw error;
  }
}

export interface FinalReceipt {
  readonly decision: IssuedDecision;
  readonly final: FinalOutcome;
  /** Recorded actual attempt/usage; absent for failed/cancelled delivery. */
  readonly served_attempt?: FeedbackEvent;
  readonly replayed: boolean;
  readonly should_forward: boolean;
}

export function finalReceiptPayload(receipt: FinalReceipt): { replayed: boolean } {
  return { replayed: receipt.replayed };
}

interface RequestBinding {
  refs: number;
  finalDecisionId?: string;
  finalEventId?: string;
}

interface Entry {
  readonly issued: IssuedDecision;
  readonly scopeTag: string;
  readonly expiresAt: number;
  readonly events: Map<string, FeedbackEvent>;
  readonly attempts: Set<string>;
  final?: FinalOutcome;
  servedAttempt?: FeedbackEvent;
}

export interface OutcomeLedgerOptions {
  ttl_s?: number;
  max_decisions?: number;
  max_pairs?: number;
  max_attempts?: number;
  clock?: () => number;
}

export interface OutcomePlan {
  request_id: string;
  planned: RoutePair;
  authorized_pairs: readonly RoutePair[];
  learning_ref?: string;
}

/**
 * Validate against an authenticated-scope plan. Only call with a trusted scope
 * from the surrounding authentication layer, never a caller-controlled body
 * field. Acceptance occurs before returning a receipt: if later application
 * fails or the process crashes, replays are suppressed rather than applied
 * twice, and the accepted event may be lost. This is not durable accounting.
 */
export class OutcomeLedger {
  private readonly ttlS: number;
  private readonly maxDecisions: number;
  private readonly maxPairs: number;
  private readonly maxAttempts: number;
  private readonly clock: () => number;
  private lastNow?: number;
  private readonly scopeSecret = randomBytes(32);
  private readonly entries = new Map<string, Entry>();
  private readonly eventIndex = new Map<string, string>();
  private readonly requests = new Map<string, RequestBinding>();
  // Final event IDs occupy a separate namespace from attempt event IDs.
  private readonly finalEventIndex = new Map<string, string>();

  constructor(options: OutcomeLedgerOptions = {}) {
    this.ttlS = nonNegative(options.ttl_s ?? DEFAULT_TTL_S);
    this.maxDecisions = counter(options.max_decisions ?? DEFAULT_MAX_DECISIONS);
    this.maxPairs = counter(options.max_pairs ?? DEFAULT_MAX_PAIRS);
    this.maxAttempts = counter(options.max_attempts ?? DEFAULT_MAX_ATTEMPTS);
    if (![this.ttlS, this.maxDecisions, this.maxPairs, this.maxAttempts].every((n) => n > 0)) {
      throw bad("invalid_configuration");
    }
    this.clock = options.clock ?? (() => performance.now() / 1000);
  }

  private scopeTag(scope: string): string {
    return createHmac("sha256", this.scopeSecret).update(opaque(scope), "ascii").digest("hex");
  }

  private indexKey(scopeTag: string, eventId: string): string {
    return `${scopeTag}:${eventId}`;
  }

  private readClock(): number {
    // A broken operator clock is not evidence any live decision has expired.
    // Check before the ordered TTL prune or insertion.
    let now: number;
    try {
      now = this.clock();
      const expires = now + this.ttlS;
      if (typeof now !== "number" || !Number.isFinite(now) || !Number.isFinite(expires)
          || expires <= now || (this.lastNow !== undefined && now < this.lastNow)) {
        throw new Error("invalid clock");
      }
    } catch {
      throw new OutcomeLedgerError(503, "ledger_clock_invalid");
    }
    this.lastNow = now;
    return now;
  }

  private prune(now: number): void {
    // Map insertion order + fixed TTL + a monotonic clock => oldest first.
    for (const [decisionId, entry] of this.entries) {
      if (entry.expiresAt > now) break;
      this.entries.delete(decisionId);
      for (const eventId of entry.events.keys()) {
        this.eventIndex.delete(this.indexKey(entry.scopeTag, eventId));
      }
      const requestKey = this.indexKey(entry.scopeTag, entry.issued.request_id);
      const binding = this.requests.get(requestKey)!;
      binding.refs -= 1;
      if (binding.refs === 0) {
        if (binding.finalEventId !== undefined) {
          this.finalEventIndex.delete(this.indexKey(entry.scopeTag, binding.finalEventId));
        }
        this.requests.delete(requestKey);
      }
    }
  }

  issue(scope: string, plan: OutcomePlan): IssuedDecision {
    const scopeTag = this.scopeTag(scope);
    if (typeof plan !== "object" || plan === null || Array.isArray(plan)) throw bad("invalid_plan");
    const requestId = opaque(plan.request_id);
    const planned = normalizePair(plan.planned);
    const learningRef = plan.learning_ref === undefined ? undefined : opaque(plan.learning_ref);
    const suppliedPairs = plan.authorized_pairs;
    if (!Array.isArray(suppliedPairs)) throw bad("invalid_plan");
    // Snapshot once, bounded even if a mutable caller edits its source.
    const count = suppliedPairs.length;
    if (!count || count > this.maxPairs) throw bad("invalid_plan");
    const snapshot: unknown[] = [];
    for (let i = 0; i < count; i++) snapshot.push(suppliedPairs[i]);
    const allowed = new Map<string, RoutePair>();
    for (const item of snapshot) {
      const pair = normalizePair(item);
      const key = pairKey(pair);
      if (!allowed.has(key)) allowed.set(key, pair);
    }
    if (!allowed.has(pairKey(planned))) throw bad("invalid_plan");
    const now = this.readClock();
    this.prune(now);
    if (this.entries.size >= this.maxDecisions) {
      // Never evict a live decision to make room.
      throw new OutcomeLedgerError(503, "ledger_capacity");
    }
    let decisionId = randomBytes(24).toString("base64url");
    while (this.entries.has(decisionId)) decisionId = randomBytes(24).toString("base64url");
    const issued: IssuedDecision = Object.freeze({
      decision_id: decisionId, request_id: requestId, planned,
      authorized_pairs: Object.freeze([...allowed.values()]),
      ...(learningRef === undefined ? {} : { learning_ref: learningRef }),
    });
    this.entries.set(decisionId, {
      issued, scopeTag, expiresAt: now + this.ttlS,
      events: new Map(), attempts: new Set(),
    });
    const requestKey = this.indexKey(scopeTag, requestId);
    const binding = this.requests.get(requestKey) ?? { refs: 0 };
    binding.refs += 1;
    this.requests.set(requestKey, binding);
    return issued;
  }

  record(scope: string, feedback: unknown): FeedbackReceipt {
    const scopeTag = this.scopeTag(scope);
    const event = normalizeFeedbackEvent(feedback);
    this.prune(this.readClock());
    const entry = this.entries.get(event.decision_id);
    if (entry === undefined || !timingSafeEqual(Buffer.from(entry.scopeTag, "hex"), Buffer.from(scopeTag, "hex"))) {
      // Expired, unknown and wrong scope deliberately look identical.
      throw new OutcomeLedgerError(404, "decision_not_found");
    }
    const issued = entry.issued;
    if (event.request_id !== issued.request_id) throw new OutcomeLedgerError(409, "request_conflict");
    const actualKey = pairKey(event.actual);
    if (!issued.authorized_pairs.some((p) => pairKey(p) === actualKey)) {
      throw new OutcomeLedgerError(409, "unauthorized_pair");
    }
    const index = this.indexKey(scopeTag, event.event_id);
    const previously = this.eventIndex.get(index);
    if (previously !== undefined) {
      const previousEvent = entry.events.get(event.event_id);
      if (previously !== event.decision_id || previousEvent === undefined
          || JSON.stringify(previousEvent) !== JSON.stringify(event)) {
        throw new OutcomeLedgerError(409, "event_conflict");
      }
      return Object.freeze({ decision: issued, event: previousEvent, replayed: true, should_forward: false });
    }
    if (entry.attempts.has(event.attempt_id)) throw new OutcomeLedgerError(409, "attempt_conflict");
    if (entry.attempts.size >= this.maxAttempts) throw new OutcomeLedgerError(409, "attempt_capacity");
    // Synchronous, no awaits; nothing can interleave with these writes within
    // one JS event loop. Worker processes deliberately have separate ledgers.
    entry.events.set(event.event_id, event);
    entry.attempts.add(event.attempt_id);
    this.eventIndex.set(index, event.decision_id);
    return Object.freeze({ decision: issued, event, replayed: false, should_forward: true });
  }

  /**
   * Accept one authoritative terminal request result. Success must reference
   * an accepted successful attempt belonging to the decision. This accepts
   * the trusted gateway's final-served attribution; it does not infer a
   * winner or mutate session state. Late attempts cannot change the result.
   */
  finalize(scope: string, payload: unknown): FinalReceipt {
    const scopeTag = this.scopeTag(scope);
    const result = normalizeFinalOutcome(payload);
    this.prune(this.readClock());
    const entry = this.entries.get(result.decision_id);
    if (entry === undefined || !timingSafeEqual(Buffer.from(entry.scopeTag, "hex"), Buffer.from(scopeTag, "hex"))) {
      throw new OutcomeLedgerError(404, "decision_not_found");
    }
    const issued = entry.issued;
    if (result.request_id !== issued.request_id) throw new OutcomeLedgerError(409, "request_conflict");

    const eventKey = this.indexKey(scopeTag, result.final_event_id);
    const previously = this.finalEventIndex.get(eventKey);
    if (previously !== undefined) {
      if (previously !== result.decision_id || entry.final === undefined
          || JSON.stringify(entry.final) !== JSON.stringify(result)) {
        throw new OutcomeLedgerError(409, "final_event_conflict");
      }
      return Object.freeze({
        decision: issued, final: entry.final,
        ...(entry.servedAttempt === undefined ? {} : { served_attempt: entry.servedAttempt }),
        replayed: true, should_forward: false,
      });
    }
    const binding = this.requests.get(this.indexKey(scopeTag, result.request_id))!;
    if (binding.finalDecisionId !== undefined) throw new OutcomeLedgerError(409, "request_final_conflict");

    let servedAttempt: FeedbackEvent | undefined;
    if (result.served_attempt_id !== undefined) {
      for (const event of entry.events.values()) {
        if (event.attempt_id === result.served_attempt_id) {
          servedAttempt = event;
          break;
        }
      }
      if (servedAttempt === undefined) {
        // Reordered delivery: no final ID is reserved if the attempt is missing.
        throw new OutcomeLedgerError(409, "served_attempt_not_found");
      }
      if (servedAttempt.outcome !== "succeeded") {
        throw new OutcomeLedgerError(409, "served_attempt_not_successful");
      }
    }

    // Commit acceptance before a caller can attempt external application.
    entry.final = result;
    entry.servedAttempt = servedAttempt;
    binding.finalDecisionId = result.decision_id;
    binding.finalEventId = result.final_event_id;
    this.finalEventIndex.set(eventKey, result.decision_id);
    return Object.freeze({
      decision: issued, final: result,
      ...(servedAttempt === undefined ? {} : { served_attempt: servedAttempt }),
      replayed: false, should_forward: true,
    });
  }
}
