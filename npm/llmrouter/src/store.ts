/**
 * Durable router state: sessions, backend health, fingerprints.
 *
 * The TypeScript counterpart of llmrouter/store.py, sharing the SAME snapshot
 * format (`llmrouter-state-v1`) — a Python router and a Node router can pick
 * up each other's learning state after a restart.
 *
 * Every stored timestamp is rebased onto the CURRENT monotonic clock at
 * restore, because monotonic clocks are process-relative: a session with
 * 40 minutes of TTL left when saved has 40 minutes left after restore.
 *
 * This module is pure JSON in / state out; file I/O belongs to the caller
 * (cli.ts does an atomic write: tmp + rename).
 */
import { nowMonotonic } from "./clock.js";
import { CANONICAL_V2 } from "./canonical_identity.js";
import { SessionPolicy, SessionStore } from "./affinity.js";
import { BackendRegistry } from "./backends.js";
import { FingerprintRegistry } from "./signals.js";
import { WorkloadClass, WorkloadSource } from "./types.js";
import type { PolicyEngine } from "./policy.js";

export const SNAPSHOT_FORMAT = "llmrouter-state-v1";
export const SNAPSHOT_VERSION = 1;
export const CANONICAL_SNAPSHOT_FORMAT = "llmrouter-state-canonical-v2";

export interface Snapshot {
  format: string;
  version: number;
  saved_wall: number;
  sessions: Record<string, Record<string, unknown>>;
  backend_health: Record<string, Record<string, unknown>>;
  fingerprints: {
    map: Record<string, { workload: string; source: string; confidence: number; reason: string }>;
    seen_by_client: Record<string, string[]>;
  };
  // pairs/counters are Python-side (delegation + billing live there);
  // they are preserved untouched if present.
  [key: string]: unknown;
}

export function takeSnapshot(engine: PolicyEngine): Snapshot {
  const mono = nowMonotonic();
  const age = (v: number | null | undefined): number | null =>
    v === null || v === undefined ? null : mono - v;

  const sessions: Snapshot["sessions"] = {};
  for (const s of engine.sessions.all()) {
    const [hits, total] = s.ewma;
    const expiresAge = s.expiresAt ? mono - s.expiresAt : 0.0;
    sessions[s.sessionKey] = {
      workload: s.workload, source: s.source, confidence: s.confidence,
      pinned_model: s.pinnedModel, pinned_backend: s.pinnedBackend,
      pinned_at_age: age(s.pinnedAt),
      switched_at_age: age(s.switchedAt),
      expires_in: expiresAge,
      // Distinguish a known deadline at equality from the old unset zero.
      ...(s.expiresAt && expiresAge === 0 ? {expires_at_set: true} : {}),
      turns_seen: s.turnsSeen,
      turns_seen_semantics: s.turnsSeenSemantics,
      prefix_tokens: s.prefixTokens,
      observed_cache_hit_rate: s.observedCacheHitRate,
      ewma_hits: hits, ewma_total: total,
      stranded_count: s.strandedCount,
      invalidators_hash: s.invalidatorsHash,
      last_seen_age: age(s.lastSeen),
    };
  }

  const health: Snapshot["backend_health"] = {};
  for (const h of engine.backends.allHealth()) {
    const openAge = h.openUntil ? mono - h.openUntil : 0.0;
    // Programmatic backend IDs can be ordinary object property names,
    // including __proto__. Write an own data field rather than invoking an
    // inherited setter, preserving the ordinary snapshot object and JSON.
    Object.defineProperty(health, h.backendId, {
      value: {
        successes: h.successes, failures: h.failures,
        consecutive_failures: h.consecutiveFailures,
        ewma_latency_ms: h.ewmaLatencyMs, p99_latency_ms: h.p99LatencyMs,
        open_until_age: openAge,
        // Distinguish a real deadline exactly at the saved clock from the old
        // zero sentinel; old readers ignore the optional marker.
        ...(h.openUntil > 0 && openAge === 0 ? {open_until_set: true} : {}),
        rate_limited_until_age: h.rateLimitedUntil ? mono - h.rateLimitedUntil : 0.0,
        last_error: h.lastError,
      },
      enumerable: true, writable: true, configurable: true,
    });
  }

  const canonical = engine.identity.scheme === CANONICAL_V2;
  return {
    format: canonical ? CANONICAL_SNAPSHOT_FORMAT : SNAPSHOT_FORMAT,
    version: canonical ? 2 : SNAPSHOT_VERSION,
    ...(canonical ? {identity_namespace: engine.identity.namespace, writer_runtime: "node"} : {}),
    saved_wall: Date.now() / 1000,
    sessions,
    backend_health: health,
    fingerprints: dumpFingerprints(engine.resolver.fingerprints),
  };
}

export function validateSnapshotIdentity(engine: PolicyEngine, snap: Snapshot): void {
  if (engine.identity.scheme === CANONICAL_V2) {
    if (snap.format !== CANONICAL_SNAPSHOT_FORMAT || snap.version !== 2
        || snap.identity_namespace !== engine.identity.namespace || snap.writer_runtime !== "node") {
      throw new Error("canonical-v2 state scheme, namespace or runtime mismatch; use a fresh state path");
    }
  } else if (snap.format !== SNAPSHOT_FORMAT || Object.hasOwn(snap, "identity_namespace")
      || Object.hasOwn(snap, "writer_runtime")) {
    throw new Error("not an llmrouter state snapshot for legacy-v1; use the original identity scheme");
  }
}

function healthAge(value: unknown): number {
  if (value === null || value === undefined) return 0;
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new Error("invalid health deadline snapshot");
  }
  return value;
}

function rebaseHealthDeadline(age: number, now: number, circuit: boolean, due = false): number {
  if (age < 0) {
    const deadline = now - age;
    if (!Number.isFinite(deadline) || deadline <= now) {
      throw new Error("unrepresentable health deadline snapshot");
    }
    return deadline;
  }
  if (!circuit || (age === 0 && !due)) return 0;
  // An elapsed circuit is HALF_OPEN, not closed. A younger monotonic origin
  // must not silently discard its canary phase.
  if (now <= 0) throw new Error("cannot represent due circuit at this restore clock");
  const deadline = now - age;
  return deadline > 0 ? deadline : now;
}

function healthDeadlines(data: Snapshot["backend_health"] | null | undefined,
                         now: number): Map<string, readonly [number, number]> {
  if (!Number.isFinite(now) || now < 0) throw new Error("invalid health restore clock");
  const deadlines = new Map<string, readonly [number, number]>();
  if (data === null || data === undefined) return deadlines;
  if (typeof data !== "object" || Array.isArray(data)) throw new Error("invalid health deadline snapshot");
  for (const [bid, d] of Object.entries(data)) {
    if (typeof d !== "object" || d === null || Array.isArray(d)) throw new Error("invalid health deadline snapshot");
    const rawOpen = d.open_until_age;
    const openAge = healthAge(rawOpen);
    const rateAge = healthAge(d.rate_limited_until_age);
    const due = Object.hasOwn(d, "open_until_set");
    if (due && (d.open_until_set !== true || typeof rawOpen !== "number" || openAge !== 0)) {
      throw new Error("invalid health deadline snapshot marker");
    }
    deadlines.set(bid, [rebaseHealthDeadline(openAge, now, true, due),
                        rebaseHealthDeadline(rateAge, now, false)]);
  }
  return deadlines;
}

function sessionDeadlines(data: Snapshot["sessions"] | null | undefined,
                          now: number): Map<string, number> {
  if (!Number.isFinite(now) || now < 0) throw new Error("invalid session restore clock");
  const deadlines = new Map<string, number>();
  if (data === null || data === undefined) return deadlines;
  if (typeof data !== "object" || Array.isArray(data)) throw new Error("invalid session deadline snapshot");
  for (const [key, d] of Object.entries(data)) {
    if (typeof d !== "object" || d === null || Array.isArray(d)) throw new Error("invalid session deadline snapshot");
    const rawAge = d.expires_in;
    const age = rawAge === null || rawAge === undefined ? 0 : rawAge;
    if (typeof age !== "number" || !Number.isFinite(age)) throw new Error("invalid session deadline snapshot");
    const due = Object.hasOwn(d, "expires_at_set");
    if (due && (d.expires_at_set !== true || typeof rawAge !== "number" || age !== 0)) {
      throw new Error("invalid session deadline snapshot marker");
    }
    let deadline: number;
    if (age === 0) {
      if (due && now === 0) throw new Error("cannot represent due session at this restore clock");
      deadline = due ? now : 0;
    } else {
      deadline = now - age;
      if (!Number.isFinite(deadline) || (age < 0 && deadline <= now)) {
        throw new Error("unrepresentable session deadline snapshot");
      }
      // A positive age was already expired; rounding at the new origin
      // cannot make it unset zero or an equality-live deadline.
      if (age > 0 && (deadline === 0 || deadline >= now)) deadline = -Number.MIN_VALUE;
    }
    deadlines.set(key, deadline);
  }
  return deadlines;
}

export function restoreSnapshot(engine: PolicyEngine, snap: Snapshot): void {
  validateSnapshotIdentity(engine, snap);
  const now = nowMonotonic();
  // Reject malformed deadline fields before restoring any sessions/health.
  const deadlines = healthDeadlines(snap.backend_health, now);
  const sessionExpiry = sessionDeadlines(snap.sessions, now);

  for (const [key, d] of Object.entries(snap.sessions ?? {})) {
    const switchedAge = d.switched_at_age as number | null;
    const sess = new SessionPolicy(
      key,
      d.workload as WorkloadClass,
      d.source as WorkloadSource,
      Number(d.confidence),
      String(d.pinned_model),
      String(d.pinned_backend),
      now - Number(d.pinned_at_age ?? 0),
    );
    sess.switchedAt = switchedAge === null ? null : now - switchedAge;
    sess.expiresAt = sessionExpiry.get(key)!;
    sess.turnsSeen = Number(d.turns_seen ?? 0);
    sess.turnsSeenSemantics = d.turns_seen_semantics === "recorded"
      ? "recorded" : "legacy_lookup_baseline";
    sess.prefixTokens = Number(d.prefix_tokens ?? 0);
    sess.observedCacheHitRate =
      (d.observed_cache_hit_rate as number | null | undefined) ?? null;
    sess.hydrateEwma(
      Number(d.ewma_hits ?? 0), Number(d.ewma_total ?? 0),
      sess.observedCacheHitRate,
    );
    sess.strandedCount = Number(d.stranded_count ?? 0);
    sess.invalidatorsHash = (d.invalidators_hash as string | null) ?? null;
    sess.lastSeen = now - Number(d.last_seen_age ?? 0);
    engine.sessions.restore(sess);
  }

  for (const [bid, d] of Object.entries(snap.backend_health ?? {})) {
    const h = engine.backends.health(bid);
    h.successes = Number(d.successes ?? 0);
    h.failures = Number(d.failures ?? 0);
    h.consecutiveFailures = Number(d.consecutive_failures ?? 0);
    h.ewmaLatencyMs = Number(d.ewma_latency_ms ?? 0);
    h.p99LatencyMs = Number(d.p99_latency_ms ?? 0);
    // in_flight and half_open_probes are deliberately NOT restored: the
    // requests they count died with the old process.
    h.inFlight = 0;
    h.halfOpenProbes = 0;
    const [openUntil, rateLimitedUntil] = deadlines.get(bid)!;
    h.openUntil = openUntil;
    h.rateLimitedUntil = rateLimitedUntil;
    h.lastError = (d.last_error as string | null) ?? null;
  }

  loadFingerprints(engine.resolver.fingerprints, snap.fingerprints);
}

// --------------------------------------------------------------------------- //
function dumpFingerprints(fpr: FingerprintRegistry): Snapshot["fingerprints"] {
  const map: Snapshot["fingerprints"]["map"] = {};
  for (const [fp, sig] of fpr.snapshotMap()) {
    map[fp] = {
      workload: sig.workload, source: sig.source,
      confidence: sig.confidence, reason: sig.reason,
    };
  }
  return { map, seen_by_client: fpr.snapshotSeenByClient() };
}

function loadFingerprints(
  fpr: FingerprintRegistry,
  data: Snapshot["fingerprints"] | undefined,
): void {
  if (!data) return;
  for (const [fp, d] of Object.entries(data.map ?? {})) {
    fpr.hydrate(fp, {
      workload: d.workload as WorkloadClass,
      source: d.source as WorkloadSource,
      confidence: Number(d.confidence),
      reason: String(d.reason ?? ""),
    });
  }
  for (const [client, fps] of Object.entries(data.seen_by_client ?? {})) {
    for (const fp of fps) fpr.observe(fp, client === "anon" ? null : client);
  }
}
