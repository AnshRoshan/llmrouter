# Guarded final-served cache affinity (opt-in library)

This primitive builds on the decision/attempt and authoritative final-served
[ledger contract](GATEWAY-OUTCOMES.md). It is **not an enabled HTTP endpoint**:
the initial session-stateless outcome route can continue recording attempts
without session learning. It does not enable learning in the legacy sidecar.

A gateway must authenticate first, use a tenant-isolated existing
`SessionStore` (or an explicitly partitioned store with equivalent isolation),
and maintain one authoritative guard per scope/session ownership boundary.
The store itself does not verify tenant ownership. The caller must serialize
every store mutation with guard operations using its routing/session owner
lock; the guard's internal lock serializes its own Python operations only.
Use the same monotonic time base as the session store.

## One finalization owner

Python:

```python
from llmrouter.final_affinity import FinalAffinityGuard
from llmrouter.outcomes import OutcomeLedger, RoutePair

# store already contains the tenant-owned live session; scope and session key
# come from trusted server context, not an unauthenticated gateway body.
ledger = OutcomeLedger()
guard = FinalAffinityGuard(store, trusted_scope, ledger)
pinned = RoutePair("model-a", "backend-a")
fallback = RoutePair("model-b", "backend-b")
decision = guard.issue(
    trusted_scope, session_key=internal_session_key, request_id="req-1",
    planned=pinned, authorized_pairs=[pinned, fallback],
)

# Actual terminal attempt reporting stays with the verified ledger.
ledger.record(trusted_scope, {
    "request_id": "req-1", "decision_id": decision.decision_id,
    "event_id": "evt-1", "attempt_id": "try-1",
    "actual": pinned.to_payload(), "outcome": "succeeded",
    "usage": {"input_tokens": 2000, "output_tokens": 100,
              "cache_read_tokens": 8000, "cache_write_tokens": 0,
              "cache_miss_tokens": 2000},
})

# Finalize a guarded decision through the guard, NOT ledger.finalize first.
result = guard.finalize(trusted_scope, {
    "request_id": "req-1", "decision_id": decision.decision_id,
    "final_event_id": "final-1", "outcome": "succeeded",
    "served_attempt_id": "try-1",
})
assert result.learning_applied
```

Node exports `FinalAffinityGuard` and `guardedFinalReceiptPayload`:

```ts
const guard = new FinalAffinityGuard(store, trustedScope, ledger);
const decision = guard.issue(trustedScope, {
  session_key: internalSessionKey, request_id: "req-1",
  planned: pinned, authorized_pairs: [pinned, fallback],
});
// ledger.record(trustedScope, attemptPayload)
const result = guard.finalize(trustedScope, finalPayload);
```

The returned object carries the actual verified ledger `receipt`,
`learning_status`, and `learning_applied`. Python `result.to_payload()`
and Node `guardedFinalReceiptPayload(result)` give the response fields
including replay status. The guard internally calls the authoritative ledger's
`finalize` and only considers its fresh receipt; there is no public method
to apply arbitrary receipt-shaped request data. A prior direct ledger
finalization makes a guard retry a replay, not new learning.

## Exactly what can change

Guarded issuance mints a random, opaque generation `learning_ref` internally
only for an existing, known live session and binds it to the actual issued
decision ID. It replaces the previous generation for that scoped session.
No new session is created; no raw session key, prompt, provider response or
credential is sent to the ledger. The guard holds a keyed session tag, a
weak reference to the existing session object, and a cache-identity/state
snapshot. Unknown/expired sessions, ambiguous state, or generation capacity
produce a valid decision without a learning reference. Invalidate a pending
generation with `guard.invalidate(scope, session_key)` (Node same method)
before a different unguarded session path; otherwise use the guard for every
new session-bearing issuance.

A fresh, successful authoritative final updates the existing session's EWMA
only when all checks hold: the exact issued decision owns the latest
generation; the store still contains the same live session instance; the
pin, invalidators, turn/prefix/time/switch fields and prior EWMA are unchanged
since guarded issuance; the actual served pair was explicitly authorized and
is exactly the currently pinned model **and backend**. The winning attempt's
validated disjoint read tokens and optional learning-miss count (otherwise
actual cache-write tokens) provide the sample. A genuine zero-hit observation
with positive misses is learned; unknown usage or no observed cache tokens
does not become a false zero. No usage is billed from a final receipt.

Only the existing EWMA accumulators are changed. No repin, TTL extension,
turn count, prefix length, switch lock, cost, backend health, durable state or
other route state is modified. A successful fallback to a different pinned
pair reports `route_mismatch` without learning, even if it was authorized.
The existing SessionPolicy has one pinned pair and one EWMA; switching pairs
safely would require an explicit cache-state reset/transition and a coherent
forced-vs-economic migration/no-oscillation policy. Do not use the fallback's
hit rate to train the old pin or infer a new pin from this helper.

Typical non-learning statuses: `replayed`, `no_generation`,
`stale_generation`, `decision_mismatch`, `not_succeeded`,
`unknown_session`, `expired_session`, `session_changed`,
`route_mismatch`, `missing_usage`, `no_cache_observation`,
and `clock_invalid`. These do not mutate SessionPolicy. Wrong scope and
invalid/unauthorized finalization requests remain hard ledger errors.
Rejecting a new guarded issuance does not supersede a prior accepted
generation.

## Bounds and delivery limits

Generation state is process-local, one latest entry per live tracked scoped
session with a default one-hour fixed TTL and at most 1024 tracked sessions
(configurable `ttl_s` and `max_generations`). Entries retain only weak
session references, are pruned by monotonic age, and are not evicted live to
make room. A new generation for the same session replaces the old one, so an
out-of-order earlier final cannot update it. A missing/expired/unbound
generation can still be finalized and accounted for as a validated request
outcome independently of learning. Capacity of the underlying decision
ledger remains separate.

The ledger accepts the final **before** the guard considers learning. If the
guard's clock is invalid, the session has changed, a process crashes, or an
application fails, learning can be permanently lost; a later replay won't
apply it again. There is no cross-process exactly-once or durable learning
guarantee and no new persistence format. One scope owner, serialized access,
and valid state are required before this opt-in helper is integrated into a
sessionful gateway path.
