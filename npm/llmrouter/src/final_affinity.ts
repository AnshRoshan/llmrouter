/**
 * Opt-in, process-local cache-hit learning from verified final served outcomes.
 * No HTTP integration, automatic repin, session touch, decision/cost mutation.
 * The owner must isolate the SessionStore by tenant and serialize mutations.
 */
import { createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { performance } from "node:perf_hooks";
import { SessionPolicy, SessionStore } from "./affinity.js";
import { OutcomeLedger, OutcomeLedgerError } from "./outcomes.js";
import type { FinalReceipt, IssuedDecision, RoutePair } from "./outcomes.js";

const DEFAULT_GENERATION_TTL_S = 3600;
const DEFAULT_MAX_GENERATIONS = 1024;

export interface GuardedFinalReceipt {
  readonly receipt: FinalReceipt;
  readonly learning_status: string;
  readonly learning_applied: boolean;
}

export function guardedFinalReceiptPayload(result: GuardedFinalReceipt): {
  replayed: boolean; learning_applied: boolean; learning_status: string;
} {
  return {
    replayed: result.receipt.replayed,
    learning_applied: result.learning_applied,
    learning_status: result.learning_status,
  };
}

export interface FinalAffinityOptions {
  ttl_s?: number;
  max_generations?: number;
  clock?: () => number;
}

export interface GuardedAffinityPlan {
  session_key: string;
  request_id: string;
  planned: RoutePair;
  authorized_pairs: readonly RoutePair[];
}

interface Snapshot {
  readonly pair: RoutePair;
  readonly state: readonly unknown[];
}

interface Generation {
  readonly token: string;
  readonly sessionTag: string;
  readonly session: WeakRef<SessionPolicy>;
  readonly snapshot: Snapshot;
  readonly decisionId: string;
  readonly expiresAt: number;
  consumed: boolean;
}

function opaque(value: unknown): value is string {
  return typeof value === "string" && value.length >= 1 && value.length <= 128
    && !/[^A-Za-z0-9._:-]/.test(value);
}

function samePair(a: RoutePair, b: RoutePair): boolean {
  return a.model_id === b.model_id && a.backend_id === b.backend_id;
}

function snapshot(session: SessionPolicy): Snapshot | undefined {
  const [hits, total] = session.ewma;
  const observed = session.observedCacheHitRate;
  if (!Number.isFinite(hits) || !Number.isFinite(total) || hits < 0 || hits > total
      || (observed !== null && !(observed >= 0 && observed <= 1))) return undefined;
  const routeName = (name: unknown): name is string => typeof name === "string"
    && name.length > 0 && !name.startsWith(" ") && !name.endsWith(" ")
    && Buffer.byteLength(name,"utf8") <= 256
    && !/[\u0000-\u001f\u007f-\u009f\ud800-\udfff]/u.test(name);
  if (!routeName(session.pinnedModel) || !routeName(session.pinnedBackend)) return undefined;
  return {
    pair: {model_id: session.pinnedModel, backend_id: session.pinnedBackend},
    state: [
      session.workload, session.source, session.confidence, session.pinnedAt,
      session.switchedAt, session.invalidatorsHash, session.prefixTokens,
      session.turnsSeen, session.strandedCount, session.expiresAt, session.lastSeen,
      hits, total, observed,
    ],
  };
}

function sameSnapshot(a: Snapshot | undefined, b: Snapshot): boolean {
  return a !== undefined && samePair(a.pair, b.pair)
    && a.state.length === b.state.length && a.state.every((value,i) => Object.is(value,b.state[i]));
}

function live(session: SessionPolicy, now: number): boolean {
  return Number.isFinite(session.expiresAt) && session.expiresAt !== 0 && session.expiresAt > now;
}

/** One owner of guarded issuance/finalization per trusted, isolated scope. */
export class FinalAffinityGuard {
  private readonly secret = randomBytes(32);
  private readonly scopeDigest: string;
  private readonly ttlS: number;
  private readonly maxGenerations: number;
  private readonly clock: () => number;
  private lastNow?: number;
  private readonly entries = new Map<string, Generation>();
  private readonly generations = new Map<string, Generation>();

  constructor(private readonly sessions: SessionStore, trustedScope: string,
              private readonly ledger: OutcomeLedger, options: FinalAffinityOptions = {}) {
    this.ttlS = options.ttl_s ?? DEFAULT_GENERATION_TTL_S;
    this.maxGenerations = options.max_generations ?? DEFAULT_MAX_GENERATIONS;
    if (!(sessions instanceof SessionStore) || !(ledger instanceof OutcomeLedger)
        || !opaque(trustedScope) || !Number.isFinite(this.ttlS) || this.ttlS <= 0
        || !Number.isSafeInteger(this.maxGenerations) || this.maxGenerations <= 0) {
      throw new Error("invalid affinity guard configuration");
    }
    this.scopeDigest = this.tag("scope", trustedScope);
    this.clock = options.clock ?? (() => performance.now() / 1000);
  }

  private tag(domain: string, value: string): string {
    return createHmac("sha256",this.secret).update(domain+"\0"+value,"utf8").digest("hex");
  }

  private checkScope(scope: string): void {
    if (!opaque(scope) || !timingSafeEqual(Buffer.from(this.scopeDigest,"hex"),Buffer.from(this.tag("scope",scope),"hex"))) {
      throw new OutcomeLedgerError(404,"decision_not_found");
    }
  }

  private sessionTag(sessionKey: string): string {
    if (typeof sessionKey !== "string" || !sessionKey.length || sessionKey.length > 4096
        || Buffer.byteLength(sessionKey,"utf8") > 4096 || /[\ud800-\udfff]/u.test(sessionKey)) {
      throw new OutcomeLedgerError(400,"invalid_session_reference");
    }
    return this.tag("session",sessionKey);
  }

  private readClock(): number {
    let now: number;
    try {
      now = this.clock();
      const expires = now + this.ttlS;
      if (typeof now !== "number" || !Number.isFinite(now) || !Number.isFinite(expires)
          || expires <= now || (this.lastNow !== undefined && now < this.lastNow)) throw Error("invalid clock");
    } catch {
      throw new OutcomeLedgerError(503,"affinity_clock_invalid");
    }
    this.lastNow = now;
    return now;
  }

  private remove(tag: string): void {
    const old = this.entries.get(tag);
    if (old !== undefined) {
      this.entries.delete(tag);
      this.generations.delete(old.token);
    }
  }

  private prune(now: number): void {
    for (const [tag,entry] of this.entries) {
      if (entry.expiresAt > now) break;
      this.remove(tag);
    }
  }

  /** Issue and bind the generation to an actual ledger decision. */
  issue(scope: string, plan: GuardedAffinityPlan): IssuedDecision {
    this.checkScope(scope);
    const tag = this.sessionTag(plan.session_key);
    const now = this.readClock();
    this.prune(now);
    const session = this.sessions.peek(plan.session_key);
    let state: Snapshot | undefined;
    if (session !== null && live(session,now)) {
      try {
        if (this.sessionTag(session.sessionKey) === tag) state = snapshot(session);
      } catch (error) {
        if (!(error instanceof OutcomeLedgerError)) throw error;
      }
    }
    let token: string | undefined;
    if (state !== undefined && (this.entries.has(tag) || this.entries.size < this.maxGenerations)) {
      token = randomBytes(24).toString("base64url");
      while (this.generations.has(token)) token = randomBytes(24).toString("base64url");
    }
    const decision = this.ledger.issue(scope,{
      request_id:plan.request_id, planned:plan.planned, authorized_pairs:plan.authorized_pairs,
      ...(token === undefined ? {} : {learning_ref:token}),
    });
    // Only a successfully issued request supersedes an earlier generation.
    this.remove(tag);
    if (token !== undefined && session !== null && state !== undefined) {
      const entry: Generation = {
        token, sessionTag:tag, session:new WeakRef(session), snapshot:state,
        decisionId:decision.decision_id, expiresAt:now+this.ttlS, consumed:false,
      };
      this.entries.set(tag,entry);
      this.generations.set(token,entry);
    }
    return decision;
  }

  /** Call before a non-guarded session use; no actual session mutation. */
  invalidate(scope: string, sessionKey: string): void {
    this.checkScope(scope);
    this.remove(this.sessionTag(sessionKey));
  }

  /** Verify via the owned ledger internally; do not consume fabricated receipts. */
  finalize(scope: string, payload: unknown): GuardedFinalReceipt {
    this.checkScope(scope);
    const receipt = this.ledger.finalize(scope,payload);
    const status = this.#applyVerified(receipt);
    return Object.freeze({receipt,learning_status:status,learning_applied:status === "applied"});
  }

  #applyVerified(receipt: FinalReceipt): string {
    if (receipt.replayed) return "replayed";
    let now: number;
    try {
      now = this.readClock();
    } catch (error) {
      if (error instanceof OutcomeLedgerError) return "clock_invalid";
      throw error;
    }
    this.prune(now);
    const token = receipt.decision.learning_ref;
    if (token === undefined) return "no_generation";
    const entry = this.generations.get(token);
    if (entry === undefined || this.entries.get(entry.sessionTag) !== entry) return "stale_generation";
    if (entry.decisionId !== receipt.decision.decision_id) return "decision_mismatch";
    if (entry.consumed) return "already_consumed";
    entry.consumed = true;

    if (receipt.final.outcome !== "succeeded") return "not_succeeded";
    const attempt = receipt.served_attempt;
    if (attempt === undefined || attempt.outcome !== "succeeded") return "ambiguous_winner";
    if (!receipt.decision.authorized_pairs.some((pair)=>samePair(pair,attempt.actual))) return "unauthorized_route";

    const session = entry.session.deref();
    if (session === undefined) return "unknown_session";
    try {
      if (this.sessionTag(session.sessionKey) !== entry.sessionTag
          || this.sessions.peek(session.sessionKey) !== session) return "unknown_session";
    } catch (error) {
      if (error instanceof OutcomeLedgerError) return "unknown_session";
      throw error;
    }
    if (!live(session,now)) return "expired_session";
    if (!sameSnapshot(snapshot(session),entry.snapshot)) return "session_changed";
    if (!samePair(attempt.actual,entry.snapshot.pair)) return "route_mismatch";

    const usage = attempt.usage;
    if (usage === undefined) return "missing_usage";
    const misses = usage.cache_miss_tokens ?? usage.cache_write_tokens;
    if (usage.cache_read_tokens + misses <= 0) return "no_cache_observation";
    session.recordUsage(usage.cache_read_tokens,misses);
    return "applied";
  }
}
