/** Private process-local authoritative affinity sessions (opt-in SDK only). */
import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { performance } from "node:perf_hooks";
import { SessionPolicy } from "./affinity.js";
import {
  OutcomeLedger, OutcomeLedgerError,
  type FeedbackReceipt, type FeedbackUsage, type FinalReceipt,
  type IssuedDecision, type RoutePair,
} from "./outcomes.js";
import { WorkloadClass, WorkloadSource } from "./types.js";

const ID = /^[A-Za-z0-9._:-]{1,128}$/;
const SESSION = /^[0-9a-f]{64}$/;
const PROMPT = /^pf2:[0-9a-f]{32}$/;
const INVALIDATORS = /^iv2:[0-9a-f]{32}$/;
// JS $ matches before a trailing newline; check the entire input explicitly.
const matches = (re: RegExp, value: unknown): value is string =>
  typeof value === "string" && re.exec(value)?.[0] === value;
const positive = (value: unknown, integer = false): value is number =>
  typeof value === "number" && value > 0 && value <= Number.MAX_SAFE_INTEGER
  && (!integer || Number.isSafeInteger(value));
const error = (status: number, code: string) => new OutcomeLedgerError(status, code);

export interface AffinityPlanningContext {
  readonly session_key: string;
  readonly session: SessionPolicy | null;
}
export interface AffinityPlan {
  readonly planned: RoutePair;
  readonly authorized_pairs: readonly RoutePair[];
  readonly workload: WorkloadClass;
  readonly source: WorkloadSource;
  readonly confidence: number;
  readonly prefix_tokens?: number;
}
export interface AffinityIssuedDecision {
  readonly decision: IssuedDecision;
  readonly reused_session: boolean;
}
export interface AffinityFinalReceipt {
  readonly receipt: FinalReceipt;
  readonly status: string;
  readonly turn_recorded: boolean;
  readonly session_created: boolean;
  readonly learning_status: string;
  readonly learning_applied: boolean;
}
export function affinityFinalReceiptPayload(r: AffinityFinalReceipt) {
  return {
    replayed: r.receipt.replayed, status: r.status,
    turn_recorded: r.turn_recorded, session_created: r.session_created,
    learning_status: r.learning_status, learning_applied: r.learning_applied,
  };
}
function result(receipt: FinalReceipt, status: string,
                turnRecorded = false, sessionCreated = false,
                learningStatus = "not_applied"): AffinityFinalReceipt {
  return Object.freeze({
    receipt, status, turn_recorded: turnRecorded, session_created: sessionCreated,
    learning_status: learningStatus, learning_applied: learningStatus === "applied",
  });
}

export interface AffinityCoordinatorOptions {
  readonly session_ttl_s?: number;
  readonly pending_ttl_s?: number;
  readonly decision_ttl_s?: number;
  readonly max_sessions?: number;
  readonly max_pending?: number;
  readonly max_decisions?: number;
  readonly max_pairs?: number;
  readonly max_attempts?: number;
  readonly clock?: () => number;
}

interface SessionEntry {
  readonly policy: SessionPolicy;
  readonly promptFp: string;
}
interface Pending {
  readonly token: string;
  readonly sessionKey: string;
  readonly decisionId: string;
  readonly promptFp: string;
  readonly invFp: string;
  readonly workload: WorkloadClass;
  readonly source: WorkloadSource;
  readonly confidence: number;
  readonly prefixTokens: number;
  readonly expiresAt: number;
  readonly existing?: SessionEntry;
}

function cloneSession(s: SessionPolicy): SessionPolicy {
  const copy = new SessionPolicy(s.sessionKey, s.workload, s.source, s.confidence,
    s.pinnedModel, s.pinnedBackend, s.pinnedAt, s.lastSeen);
  copy.switchedAt = s.switchedAt;
  copy.expiresAt = s.expiresAt;
  copy.turnsSeen = s.turnsSeen;
  copy.turnsSeenSemantics = s.turnsSeenSemantics;
  copy.prefixTokens = s.prefixTokens;
  copy.hydrateEwma(...s.ewma, s.observedCacheHitRate);
  copy.strandedCount = s.strandedCount;
  copy.invalidatorsHash = s.invalidatorsHash;
  return copy;
}

function learnUsage(s: SessionPolicy, usage?: FeedbackUsage): string {
  // Ledger has validated disjoint bounded counters. No implicit perfect
  // automatic-cache hit rate when the gateway omitted miss information.
  if (usage === undefined) return "missing_usage";
  if (usage.cache_miss_tokens === undefined && usage.cache_write_tokens === 0) {
    return "missing_cache_misses";
  }
  const misses = usage.cache_miss_tokens ?? usage.cache_write_tokens;
  if (usage.cache_read_tokens + misses === 0) return "no_cache_observation";
  s.recordUsage(usage.cache_read_tokens, misses);
  return "applied";
}

/**
 * One owner per trusted tenant, one bounded pending logical request per
 * opaque session. Synchronous selector gets only a detached copy. No HTTP,
 * provider I/O, persisted state, billing, or automatic repinning.
 */
export class AffinityOutcomeCoordinator {
  readonly #secret = randomBytes(32);
  readonly #scope: Buffer;
  readonly #clock: () => number;
  readonly #sessionTtl: number;
  readonly #pendingTtl: number;
  readonly #decisionTtl: number;
  readonly #maxSessions: number;
  readonly #maxPending: number;
  readonly #maxDecisions: number;
  readonly #sessions = new Map<string, SessionEntry>();
  readonly #pending = new Map<string, Pending>();
  readonly #tokens = new Map<string, Pending>();
  readonly #requests = new Map<string, number>();
  readonly #ledger: OutcomeLedger;
  #now?: number;
  #selecting = false;

  constructor(trustedScope: string, options: AffinityCoordinatorOptions = {}) {
    const {
      session_ttl_s = 3600, pending_ttl_s = 3600, decision_ttl_s = 3600,
      max_sessions = 1024, max_pending = 1024, max_decisions = 1024,
      max_pairs = 64, max_attempts = 16, clock = () => performance.now() / 1000,
    } = options;
    if (!matches(ID, trustedScope)
      || ![session_ttl_s, pending_ttl_s, decision_ttl_s].every(v => positive(v))
      || pending_ttl_s > decision_ttl_s
      || ![max_sessions, max_pending, max_decisions, max_pairs, max_attempts].every(v => positive(v, true))
      || typeof clock !== "function") {
      throw new Error("invalid affinity coordinator configuration");
    }
    this.#scope = this.#tag("scope", trustedScope);
    this.#clock = clock;
    this.#sessionTtl = session_ttl_s;
    this.#pendingTtl = pending_ttl_s;
    this.#decisionTtl = decision_ttl_s;
    this.#maxSessions = max_sessions;
    this.#maxPending = max_pending;
    this.#maxDecisions = max_decisions;
    // The checked clock value is identical for coordinator and ledger so
    // request reservation expiry is synchronized with ledger TTL.
    this.#ledger = new OutcomeLedger({
      ttl_s: decision_ttl_s, max_decisions, max_pairs, max_attempts,
      clock: () => this.#now!,
    });
  }

  #tag(domain: string, value: string): Buffer {
    return createHmac("sha256", this.#secret).update(domain + "\0" + value, "ascii").digest();
  }
  #scopeCheck(scope: string): void {
    if (!matches(ID, scope) || !timingSafeEqual(this.#scope, this.#tag("scope", scope))) {
      throw error(404, "decision_not_found");
    }
  }
  #sessionKey(sessionRef: string): string {
    // Hex shape is NOT authentication; the trusted host must derive this
    // reference from tenant + authorized explicit session using a secret.
    if (!matches(SESSION, sessionRef)) throw error(400, "invalid_session_reference");
    return "sid:aff2:" + this.#tag("session", sessionRef).toString("hex");
  }
  #tick(): number {
    if (this.#selecting) throw error(409, "affinity_reentrant_selection");
    let now: number;
    try {
      now = this.#clock();
      if (typeof now !== "number" || !Number.isFinite(now)
        || (this.#now !== undefined && now < this.#now)
        || [this.#sessionTtl, this.#pendingTtl, this.#decisionTtl]
          .some(ttl => !Number.isFinite(now + ttl) || now + ttl <= now)) throw new Error();
    } catch { throw error(503, "affinity_clock_invalid"); }
    this.#now = now;
    this.#prune(now);
    return now;
  }
  #removePending(p: Pending): void {
    this.#pending.delete(p.sessionKey);
    this.#tokens.delete(p.token);
  }
  #prune(now: number): void {
    // Monotonic fixed TTL from insertion/refresh preserves expiry order.
    for (const [key, entry] of this.#sessions) {
      if (entry.policy.expiresAt > now) break;
      this.#sessions.delete(key);
    }
    for (const entry of this.#pending.values()) {
      if (entry.expiresAt > now) break;
      this.#removePending(entry);
    }
    for (const [key, expiry] of this.#requests) {
      if (expiry > now) break;
      this.#requests.delete(key);
    }
  }

  /** Trusted inspection only, detached and not a turn/TTL touch. */
  snapshot(scope: string, sessionRef: string): SessionPolicy | null {
    this.#scopeCheck(scope);
    const key = this.#sessionKey(sessionRef);
    this.#tick();
    const entry = this.#sessions.get(key);
    return entry ? cloneSession(entry.policy) : null;
  }

  issue(
    scope: string, plan: {
      session_ref: string; request_id: string; prompt_fingerprint: string;
      invalidators_hash: string; select: (ctx: AffinityPlanningContext) => AffinityPlan;
    },
  ): AffinityIssuedDecision {
    this.#scopeCheck(scope);
    if (plan == null || typeof plan !== "object") throw error(400, "invalid_affinity_plan");
    const { session_ref, request_id, prompt_fingerprint, invalidators_hash, select } = plan;
    const key = this.#sessionKey(session_ref);
    if (!matches(ID, request_id) || !matches(PROMPT, prompt_fingerprint)
      || !matches(INVALIDATORS, invalidators_hash) || typeof select !== "function") {
      throw error(400, "invalid_affinity_plan");
    }
    const requestTag = this.#tag("request", request_id).toString("hex");
    this.#tick();
    if (this.#requests.has(requestTag)) throw error(409, "request_already_issued");
    if (this.#pending.has(key)) throw error(409, "session_busy");
    if (this.#pending.size >= this.#maxPending) throw error(503, "affinity_pending_capacity");
    if (this.#requests.size >= this.#maxDecisions) throw error(503, "ledger_capacity");
    const existing = this.#sessions.get(key);
    if (existing) {
      if (existing.promptFp !== prompt_fingerprint
        || existing.policy.invalidatorsHash !== invalidators_hash) {
        throw error(409, "session_identity_mismatch");
      }
    } else {
      let reserved = 0;
      for (const p of this.#pending.values()) if (p.existing === undefined) reserved++;
      if (this.#sessions.size + reserved >= this.#maxSessions) {
        throw error(503, "affinity_session_capacity");
      }
    }
    const context = Object.freeze({
      session_key: key, session: existing ? cloneSession(existing.policy) : null,
    });
    this.#selecting = true;
    let planned: RoutePair, authorized_pairs: readonly RoutePair[], workload: WorkloadClass,
      source: WorkloadSource, confidence: number, prefix_tokens: number;
    try {
      const selected = select(context);
      if (selected == null || typeof selected !== "object") throw error(400, "invalid_affinity_plan");
      ({ planned, authorized_pairs, workload, source, confidence, prefix_tokens = 0 } = selected);
      if (!Object.values(WorkloadClass).includes(workload) || !Object.values(WorkloadSource).includes(source)
        || typeof confidence !== "number" || !(confidence >= 0 && confidence <= 1)
        || !Number.isSafeInteger(prefix_tokens) || prefix_tokens < 0) {
        throw error(400, "invalid_affinity_plan");
      }
    } finally { this.#selecting = false; }
    const now = this.#tick();
    if (existing && this.#sessions.get(key) !== existing) throw error(409, "session_expired");
    let token = randomBytes(24).toString("base64url");
    while (this.#tokens.has(token)) token = randomBytes(24).toString("base64url");
    this.#selecting = true;
    let decision: IssuedDecision;
    try {
      decision = this.#ledger.issue(scope, { request_id, planned, authorized_pairs, learning_ref: token });
    } finally { this.#selecting = false; }
    const pending: Pending = Object.freeze({
      token, sessionKey: key, decisionId: decision.decision_id, promptFp: prompt_fingerprint,
      invFp: invalidators_hash, workload, source, confidence, prefixTokens: prefix_tokens,
      expiresAt: now + this.#pendingTtl, existing,
    });
    this.#pending.set(key, pending);
    this.#tokens.set(token, pending);
    this.#requests.set(requestTag, now + this.#decisionTtl);
    return Object.freeze({ decision, reused_session: existing !== undefined });
  }

  /** Only the attempt ledger changes; success is not delivery evidence. */
  record(scope: string, feedback: unknown): FeedbackReceipt {
    this.#scopeCheck(scope);
    this.#tick();
    this.#selecting = true;
    try { return this.#ledger.record(scope, feedback); }
    finally { this.#selecting = false; }
  }

  /** Single owner consumes only a verified ledger final receipt. */
  finalize(scope: string, final: unknown): AffinityFinalReceipt {
    this.#scopeCheck(scope);
    const now = this.#tick();
    this.#selecting = true;
    let receipt: FinalReceipt;
    try { receipt = this.#ledger.finalize(scope, final); }
    finally { this.#selecting = false; }
    if (receipt.replayed) return result(receipt, "replayed");
    const token = receipt.decision.learning_ref;
    const p = token === undefined ? undefined : this.#tokens.get(token);
    if (!p || p.decisionId !== receipt.decision.decision_id || this.#pending.get(p.sessionKey) !== p) {
      return result(receipt, "stale_generation");
    }
    this.#removePending(p);
    if (receipt.final.outcome !== "succeeded") return result(receipt, "not_succeeded");
    const attempt = receipt.served_attempt;
    if (!attempt || attempt.outcome !== "succeeded"
      || !receipt.decision.authorized_pairs.some(pair => pair.model_id === attempt.actual.model_id
        && pair.backend_id === attempt.actual.backend_id)) return result(receipt, "ambiguous_winner");

    const current = this.#sessions.get(p.sessionKey);
    let session: SessionPolicy, created: boolean;
    if (p.existing === undefined) {
      if (current) return result(receipt, "session_changed");
      session = new SessionPolicy(p.sessionKey, p.workload, p.source, p.confidence,
        attempt.actual.model_id, attempt.actual.backend_id, now);
      session.prefixTokens = p.prefixTokens;
      session.invalidatorsHash = p.invFp;
      created = true;
    } else {
      if (!current) return result(receipt, "expired_session");
      if (current !== p.existing || current.promptFp !== p.promptFp || current.policy.invalidatorsHash !== p.invFp) {
        return result(receipt, "session_changed");
      }
      if (current.policy.pinnedModel !== attempt.actual.model_id || current.policy.pinnedBackend !== attempt.actual.backend_id) {
        return result(receipt, "route_mismatch");
      }
      // Derive before installing a replacement, not by mutating the live pin.
      // The accepted ledger final remains consumed if derivation fails.
      session = cloneSession(current.policy);
      // The constructor argument is also a public scalar field. Preserve it
      // for the stored policy without changing existing detached view behavior.
      session.lastSeenNow = current.policy.lastSeenNow;
      created = false;
    }
    const learned = learnUsage(session, attempt.usage);
    session.recordTurn();
    session.lastSeen = now;
    session.expiresAt = now + this.#sessionTtl;
    this.#sessions.delete(p.sessionKey);
    this.#sessions.set(p.sessionKey, { policy: session, promptFp: p.promptFp });
    return result(receipt, created ? "bootstrapped" : "recorded", true, created, learned);
  }
}
