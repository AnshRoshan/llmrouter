"""Offline counterexamples to snapshot-only warm migration (issue #8).

Run this diagnostic against both actual SDKs. The Node package must already
be built. Fixed synthetic inputs only; no provider calls, files, or migration.
These assertions document today's limitations, not permanent desired behavior.
If a future format remembers the missing evidence, re-review this diagnostic.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "llmrouter" / "src"))

from llmrouter import (IdentityConfig, Router, RoutingRequest, Usage,  # noqa: E402
                       restore_snapshot, take_snapshot)
from llmrouter.fleet_config import parse_fleet  # noqa: E402

SAVED_MONO = 1000.0
SAVED_WALL = 1_000_000.0
RESTART_MONO = 20.0
DOWNTIME = 7200.0
NAMESPACE = "synthetic-tenant"

FLEET = {
    "schema": "llmrouter-fleet-v1",
    "models": [{
        "model_id": "synthetic-model", "input_per_mtok": 1, "output_per_mtok": 2,
        "context_window": 32768, "supports_tools": False, "supports_vision": False,
        "quality_prior": {k: 0.8 for k in ("agent", "chat", "rag", "batch", "code", "vision", "unknown")},
        "p50_latency_ms": 100,
        "cache": {"read_mult": 0.1, "write_mult_5m": 1, "write_mult_1h": 1,
                  "min_cacheable_tokens": 32, "ttl_options": ["5m"],
                  "ttl_refreshes_on_hit": True, "supports_mixed_ttl": False,
                  "max_breakpoints": 0},
    }],
    "backends": [{"backend_id": "synthetic-backend", "models": ["synthetic-model"],
                  "deployment": "api", "priority": 0, "cost_factor": 1}],
}

REQUEST_A = {
    "session_id": "synthetic-tenant/session-1", "workload": "chat",
    "messages": [{"role": "system", "content": "A" * 8000},
                 {"role": "user", "content": "synthetic"}],
    "constraints": {"allowed_pairs": [{"model_id": "synthetic-model",
                                       "backend_id": "synthetic-backend"}]},
}
REQUEST_B = {
    **REQUEST_A, "messages": [{"role": "system", "content": "B" * 8000},
                              REQUEST_A["messages"][1]],
}


def require(condition, label):
    if not condition:
        raise RuntimeError(f"Legacy migration diagnostic changed: {label}")


def router(identity=None):
    prices, backends = parse_fleet(FLEET)
    return Router(prices, backends, **({"identity": identity} if identity else {}))


def history(payload):
    with patch("time.monotonic", return_value=SAVED_MONO), patch("time.time", return_value=SAVED_WALL):
        r = router()
        request = RoutingRequest.from_payload(payload)
        for _ in range(2):
            r.note_decision(request, r.decide(request))
            r.note_usage(request, Usage(cache_read_tokens=900, cache_write_tokens=100))
        # A Python-owned section that a complete Node snapshot must not lose.
        r.pairs.record_outcome("synthetic-lead", "synthetic-model", cost=0.02, score=0.8)
        return take_snapshot(r)


NODE_PROBE = r"""
import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import { parseFleet, PolicyEngine, WorkloadResolver, RoutingRequest, identityConfig,
         takeSnapshot, restoreSnapshot } from './dist/index.js';
const p = JSON.parse(readFileSync(0, 'utf8'));
function clock(mono, wall) {
  Object.defineProperty(globalThis, 'performance', {value: {now: () => mono * 1000}, configurable: true});
  Date.now = () => wall * 1000;
}
clock(p.saved_mono, p.saved_wall);
function engine(identity = identityConfig()) {
  const {prices, backends} = parseFleet(p.fleet);
  return new PolicyEngine(prices, backends, new WorkloadResolver(), undefined, undefined, undefined, identity);
}
function history(payload) {
  const e = engine(), req = RoutingRequest.fromPayload(payload);
  for (let i = 0; i < 2; i++) {
    e.recordDecision(req, e.decide(req, p.saved_mono), {cacheReadTokens: 900, cacheWriteTokens: 100}, p.saved_mono);
  }
  return takeSnapshot(e);
}
const a = history(p.a), b = history(p.b);
assert.deepEqual(a, b);
const nodeSourceBefore = structuredClone(a);
const pythonSourceBefore = structuredClone(p.python_snapshot);
const oldA = RoutingRequest.fromPayload(p.a), oldB = RoutingRequest.fromPayload(p.b);
const id = identityConfig('canonical-v2', p.namespace);
const newA = RoutingRequest.fromPayload(p.a, id), newB = RoutingRequest.fromPayload(p.b, id);
assert.equal(oldA.stickyKey(), oldB.stickyKey());
assert.equal(oldA.invalidatorsFingerprint(), oldB.invalidatorsFingerprint());
assert.notEqual(newA.invalidatorsFingerprint(), newB.invalidatorsFingerprint());
assert.equal(Object.keys(a.fingerprints.map).length, 0);
const oldImplicit = [p.a,p.b].map(x => RoutingRequest.fromPayload({...x,session_id:null}));
const newImplicit = [p.a,p.b].map(x => RoutingRequest.fromPayload({...x,session_id:null},id));
assert.equal(oldImplicit[0].stickyKey(),oldImplicit[1].stickyKey());
assert.notEqual(newImplicit[0].stickyKey(),newImplicit[1].stickyKey());
const canonical = engine(id);
const canonicalBefore = takeSnapshot(canonical);
assert.throws(() => restoreSnapshot(canonical, a), /mismatch/);
assert.deepEqual(takeSnapshot(canonical), canonicalBefore);
const row = a.sessions[oldA.stickyKey()];
assert.equal(row.turns_seen, 2);
assert.equal(row.turns_seen_semantics, 'recorded');
assert(Math.abs(row.observed_cache_hit_rate - .9) < 1e-12);
assert(row.ewma_total >= .5);
assert.notEqual(row.invalidators_hash,p.python_snapshot.sessions[oldA.stickyKey()].invalidators_hash);
clock(p.restart_mono, p.saved_wall + p.downtime);
const restart = engine();
restoreSnapshot(restart, a);
const s = restart.sessions.peek(oldA.stickyKey());
assert.equal(s.expiresAt - p.restart_mono, -row.expires_in);
assert(restart.decide(oldA, p.restart_mono).reusedSession);
assert.equal(-row.expires_in, 3600);
assert.equal(s.expiresAt - p.restart_mono, 3600);
assert(p.downtime > -row.expires_in);
const imported = engine();
restoreSnapshot(imported, p.python_snapshot);   // v1 only, in memory
const rewritten = takeSnapshot(imported);
assert(Object.keys(p.python_snapshot.pairs).length > 0);
assert(p.python_snapshot.counters.decisions === 2);
assert(!Object.hasOwn(rewritten, 'pairs') && !Object.hasOwn(rewritten, 'counters'));
assert.deepEqual(a, nodeSourceBefore);
assert.deepEqual(p.python_snapshot, pythonSourceBefore);
console.log(JSON.stringify({
  equivalent_legacy_histories: true, distinct_canonical_invalidators: true,
  implicit_history_ambiguous: true, canonical_refused_legacy: true,
  source_and_refused_target_unchanged: true,
  restored_remaining_s_after_downtime: s.expiresAt - p.restart_mono,
  missing_python_sections_after_node_roundtrip: ['pairs','counters'],
  legacy_invalidator_formats_match_across_runtimes: false
}));
"""


def main():
    a, b = history(REQUEST_A), history(REQUEST_B)
    original_bytes = json.dumps(a, sort_keys=True).encode("utf-8")
    require(a == b, "distinct same-length control histories yielded equal legacy snapshots")
    old_a, old_b = map(RoutingRequest.from_payload, (REQUEST_A, REQUEST_B))
    row = a["sessions"][old_a.sticky_key()]
    require(old_a.sticky_key() == old_b.sticky_key(), "explicit legacy identity")
    require(old_a.invalidators_fingerprint() == old_b.invalidators_fingerprint(),
            "legacy invalidator does not identify historical controls")
    require(not a["fingerprints"]["map"], "declared workload needs no fingerprint record")
    require(row["turns_seen"] == 2 and row["turns_seen_semantics"] == "recorded",
            "two recorded synthetic turns")
    require(abs(row["observed_cache_hit_rate"] - 0.9) < 1e-12 and row["ewma_total"] >= 0.5,
            "observed synthetic cache rate")
    require((row["pinned_model"], row["pinned_backend"]) ==
            ("synthetic-model", "synthetic-backend"), "exact pair")

    identity = IdentityConfig("canonical-v2", NAMESPACE)
    new_a, new_b = (RoutingRequest.from_payload(p, identity=identity)
                    for p in (REQUEST_A, REQUEST_B))
    require(new_a.invalidators_fingerprint() != new_b.invalidators_fingerprint(),
            "canonical invalidators distinguish the two histories")
    implicit = [{**p, "session_id": None} for p in (REQUEST_A, REQUEST_B)]
    legacy_keys = [RoutingRequest.from_payload(p).sticky_key() for p in implicit]
    canonical_keys = [RoutingRequest.from_payload(p, identity=identity).sticky_key() for p in implicit]
    require(legacy_keys[0] == legacy_keys[1] and canonical_keys[0] != canonical_keys[1],
            "implicit historical key lacks canonical application evidence")

    saved_remaining = -row["expires_in"]  # legacy field is a SIGNED age
    require(saved_remaining == 3600, "known fixture's saved lifetime")
    with patch("time.monotonic", return_value=RESTART_MONO), patch("time.time", return_value=SAVED_WALL + DOWNTIME):
        r = router()
        restore_snapshot(r, a)  # observe existing v1 behavior in a disposable router
        remaining = r.sessions.peek(old_a.sticky_key()).expires_at - RESTART_MONO
        require(remaining == saved_remaining and DOWNTIME > saved_remaining and r.decide(old_a).reused_session,
                "legacy restore rebases remaining lifetime without subtracting wall downtime")
        canonical = router(identity=identity)
        canonical_before = take_snapshot(canonical)
        try:
            restore_snapshot(canonical, a)
        except ValueError:
            require(take_snapshot(canonical) == canonical_before,
                    "canonical refusal left complete target unchanged")
        else:
            raise RuntimeError("Legacy migration diagnostic changed: canonical accepted v1 snapshot")

    require(json.dumps(a, sort_keys=True).encode("utf-8") == original_bytes,
            "Python source material unchanged after restore/refusal")
    payload = json.dumps({"fleet": FLEET, "a": REQUEST_A, "b": REQUEST_B, "namespace": NAMESPACE,
                          "saved_mono": SAVED_MONO, "saved_wall": SAVED_WALL, "restart_mono": RESTART_MONO,
                          "downtime": DOWNTIME, "python_snapshot": a}).encode("utf-8")
    require(len(payload) < 65536, "fixed synthetic input bound")
    result = subprocess.run(["node", "--input-type=module", "-e", NODE_PROBE],
                            cwd=ROOT / "npm" / "llmrouter", input=payload,
                            capture_output=True, check=True, timeout=25)
    require(len(result.stdout) < 4096, "fixed report bound")
    node = json.loads(result.stdout)
    require(json.dumps(a, sort_keys=True).encode("utf-8") == original_bytes,
            "source material remained unchanged")
    print(json.dumps({
        "evidence": "synthetic current-sdk counterexamples, no migration",
        "python": {
            "equivalent_legacy_histories": True, "distinct_canonical_invalidators": True,
            "implicit_history_ambiguous": True, "canonical_refused_legacy": True,
            "source_and_refused_target_unchanged": True,
            "restored_remaining_s_after_downtime": remaining,
        },
        "node": node, "simulated_downtime_s": DOWNTIME, "original_remaining_s": saved_remaining,
        "source_unchanged": True,
        "conclusion": "legacy snapshot alone is not evidence for warm canonical import",
    }, indent=2))


if __name__ == "__main__":
    main()
