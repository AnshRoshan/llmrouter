# Authoritative affinity coordinator (experimental trusted SDK)

The normal v1 session API still records each explicit prediction or successful
Python completion as before. The stateless v2 HTTP decision, attempt, and final
endpoints still do **not** learn or pin a session. The existing
`FinalAffinityGuard` only applies measured cache usage to a known unchanged
pin. The new `AffinityOutcomeCoordinator` is an independent SDK building block
that owns its own process-local ledger and a **fresh private session store**
for one authenticated tenant, including authoritative bootstrap. The dedicated
experimental [private affinity HTTP mode](authoritative-affinity-http.md) uses
this coordinator and a detached scorer; the legacy and stateless endpoints do
not. Host integration must negotiate the new capability and attest delivery.

## Trusted caller contract

Use one coordinator per authenticated tenant/scope; do not expose it directly
to untrusted clients. The host must verify tenant/session ownership and the
eligible exact model/backend pairs. The `session_ref` is a stable, lower-case
64-hex **HMAC reference derived by the trusted gateway** from tenant and owned
explicit session ID (as in the verified LiteLLM host seam). Its syntax is not
authentication. A per-request fallback ID is not a stable session: the host
must require an explicit stable session for this mode. No namespace or scope
may be chosen by a caller merely by adding a field to the HTTP request.

Pass the configured canonical-v2 application (`pf2:` + 32 hex) and invalidator
(`iv2:` + 32 hex) fingerprints derived from the same request and actual
provider cache identity. They are hashed material, not raw prompts/tool data,
and not a complete provider cache key; use only the supported content identity
contract. Preserve role distinctions at the gateway. Existing live sessions
require an exact match of both fingerprints. A drift returns
`session_identity_mismatch`; use a distinct session or wait for expiry. Never
carry the previous EWMA across a changed identity silently.

The coordinator re-HMACs the session reference and stores only its opaque
internal key, not the input reference. The ledger retains only opaque request,
decision, attempt and event IDs and exact route pairs; it does not retain raw
prompts, caller IDs, or credentials. This process has no persisted session
snapshots. A process restart loses all state and receipt dedupe.

## Python or Node API

Python:
```python
from llmrouter.affinity_outcomes import AffinityOutcomeCoordinator, AffinityPlan
from llmrouter.outcomes import RoutePair
from llmrouter.types import WorkloadClass, WorkloadSource

coordinator = AffinityOutcomeCoordinator("trusted-scope")
pair = RoutePair("example/model", "example/backend")

def select(ctx):
    # ctx.session_key is an opaque internal 'sid:aff2:...' key.
    # ctx.session is None or a detached SessionPolicy copy. A real selector
    # must use this snapshot and a read-only resolver, not touch live state.
    # Example only: return the authorized known pair without provider I/O.
    return AffinityPlan(pair, [pair], WorkloadClass.CHAT,
                        WorkloadSource.EXPLICIT_TAG, 1.0)

plan = coordinator.issue(
    "trusted-scope", session_ref="a" * 64, request_id="request-opaque-id",
    prompt_fingerprint="pf2:" + "b" * 32,
    invalidators_hash="iv2:" + "c" * 32, select=select,
)
# Use the actual trusted HMAC refs and canonical fingerprints in production.
# coordinator.record(scope, normalized_attempt_event)
# coordinator.finalize(scope, host_attested_delivery_event)
```

Node imports `AffinityOutcomeCoordinator` from `llmprism` and calls
`issue(scope, { session_ref, request_id, prompt_fingerprint, invalidators_hash,
select })`, returning the same `{ decision, reused_session }`.
The selector returns `{ planned, authorized_pairs, workload, source, confidence,
prefix_tokens? }`. Use `affinityFinalReceiptPayload` to get the safe summary;
Python uses `receipt.to_payload()`.

The selector is synchronous and non-reentrant (no provider requests); it gets a
detached copy of the session inside the one-session reservation critical section.
It may mutate that copy while scoring but the live session is not touched.
Future engine integration must add detached-snapshot scoring with a read-only
resolver; the existing stateless scorer ignores the provided session, and
ordinary stateful decide paths can mutate live state. The returned
`IssuedDecision` freezes the authorized exact pair set in the owned ledger.

## Lifecycle

- A plan never creates a pin, advances a horizon or refreshes TTL. A second
  active request for the same session receives `session_busy` (409), and a
  reused request ID in the active ledger window receives
  `request_already_issued` (409). A lost plan ack is fail-closed; it is not
  safe to re-execute a model from an unacknowledged plan.
- An attempt receipt, even a success, does not create or learn a session.
  Multiple successful hedges may be recorded. Only a **new, verified final**
  receipt identifying a previously recorded successful actual attempt can
  change state. The host alone can attest whether delivery really succeeded.
- For an absent session with a valid bootstrap reservation, pin the
  authoritative **actual** authorized pair (not the recommendation), set
  the canonical identity, and record exactly one turn. For an existing live
  session, update only if the winner is exactly the unchanged pinned pair
  with the same app/invalidators. No automatic repin, even on a valid actual
  fallback or another backend. Refresh session TTL only on these accepted
  successful final records; counters have the new `recorded` provenance.
- Failed, cancelled, stale, expired, mismatched, ambiguous, conflicting and
  replayed finals never update a live session or count a turn. A final may
  be accepted by the attempt ledger after the shorter pending TTL; it
  returns `stale_generation`, and cannot mutate a newer reserved session.
- A successful, eligible delivery can advance the turn without usable cache
  data. `learning_status` distinguishes absent usage
  (`missing_usage`), omitted miss information with no positive observed
  writes (`missing_cache_misses`), explicit zero denominator
  (`no_cache_observation`), and actual EWMA application (`applied`). With
  an explicit non-additive `cache_miss_tokens` use it; ordinary input is
  never inferred as cache misses. If absent but positive writes are
  observed, use those writes as misses. Explicit zero misses with positive
  reads yields a 100% measured sample; zero reads with positive misses is an
  actual 0% sample. This normalized observed usage ratio is not guaranteed
  to equal the precise reusable-prefix hit rate.
- `snapshot(scope, session_ref)` returns a detached copy for trusted inspection,
  never a live object and no TTL refresh. The coordinator does not update
  quality, backend health, price/billing, or global routing/decision metrics.

`AffinityFinalReceipt` exposes `status`, `turn_recorded`,
`session_created`, `learning_status`, and `learning_applied`. For a replay
it returns `status: "replayed"` and all mutation flags false, not a claim
about whether the original response reached the host. The underlying
ledger emits a fresh receipt only once. A warm session's learning, turn
and TTL update are derived on a detached policy before installation. An
exception during derivation leaves that live policy unchanged, but the
accepted final remains consumed; replay does not try the update again. A
process failure or exception after acceptance can still lose an application.
There is no durable transaction or exactly-once claim. The legacy/stateless
endpoint response validation must not be silently changed; a future private
affinity capability and gateway client must negotiate new response semantics.

## Bounds and clock

Defaults: 1,024 live/reserved sessions, 1,024 pending generations, 1,024
ledger decisions, 64 route pairs per decision, 16 attempts per decision,
3,600-second session idle TTL and fixed pending/decision TTLs
(`pending_ttl_s <= decision_ttl_s`). Request IDs remain reserved until the
ledger's decision TTL, even after finalization. A session's bootstrap
reservation consumes a session slot until terminal outcome/expiry. Expired
known sessions retained by an outstanding generation are bounded by
`max_pending`. No live entry is evicted for capacity: callers receive a
503 capacity error. At the default ledger TTL, sustained unique decision
admission is at most about 0.28/sec after initial bursts
(1,024 / 3,600); size using peak outstanding reservations and
`max_decisions >= peak sustained rate * decision_ttl_s` with burst headroom.
These are prototype defaults, not high-throughput deployment sizing or
durable accounting. An injected clock must be finite and monotonic; invalid
or backward readings fail closed. The owned ledger uses the same checked
timestamp as the coordinator so reservation windows align.
