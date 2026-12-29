# Legacy explicit-session migration limits (issue #8)

Design evidence only. No migration command, production state changes, identity
default changes, or new distributed-state service are proposed here. The shipped
[canonical-v2](canonical-identity.md) namespace and its refusal to open a legacy or
opposite-runtime snapshot remain unchanged.

## What the existing snapshot can establish

An explicit gateway-scoped session ID preserves the literal `sid:` key across
schemes. That alone does **not** prove a cached prefix, a final served route, or
historical tenant ownership. Legacy snapshots do not include a trusted tenant
namespace or writer runtime; their invalidator digests cover tool schemas and
image presence, not the canonical application projection. An application
fingerprint registry is not a per-session record of historical control messages.
The recorded logical-turn marker also does not prove execution: a pure-decision
consumer can record a prediction and submit legacy usage separately.

The [offline diagnostic](../llmrouter/scripts/legacy_migration_limits.py)
observes three limits in both existing SDKs:

- Two independently built histories use the same synthetic explicit session ID,
  same tools/image presence and exact allowed pair, but distinct same-length
  system messages. With equal clocks, two recorded decisions and fabricated
  90% cache reads, the complete legacy snapshots are equal **within each
  runtime**, while canonical invalidators differ. Declared workloads need no
  fingerprint registry entry. This is missing information in the legacy
  projection, not a hash collision or a claim about every possible history.
  With implicit IDs, the same first-user text also yields the same legacy key
  even though the canonical contexts differ.
- Mocked clocks simulate 7,200 seconds of downtime after saving a session with
  3,600 seconds remaining. The existing **legacy** restore intentionally
  rebases remaining lifetime and still reuses that session; it does not
  subtract wall downtime. Thus the legacy restore behavior is not a safe
  proof of an unexpired migration window. No real wait or provider cache was
  involved.
- A Python snapshot includes an actual synthetic learned pair profile and
  counters. An in-memory Node legacy restore/snapshot roundtrip omits these
  Python-owned sections. The diagnostic does not rewrite a source file or
  approve cross-runtime transfer. Both canonical loaders still refuse legacy
  snapshots. The legacy Python and Node invalidators also differ.

Consequently there is no sound **warm import from a legacy snapshot alone**,
even for an exact explicit key and eligible pair. Do not relabel its invalidator
with a freshly computed canonical digest and reward a possibly unrelated cache.

## Acceptance contract for any future explicit-only import

This is a possible local, single-writer cutover, not a requirement to build a
new authoritative ledger. The following must be proved before any warm state
is copied:

1. The operator supplies a separately verified migration witness bound to the
   immutable source snapshot, its known original writer/runtime and actual
   tenant scope, the exact explicit gateway-issued session ID, and the prior
   canonical application/prefix and invalidator projection. An arbitrary new
   request cannot vouch for old content. The legacy source must be strict,
   unambiguous bounded UTF-8 JSON, expected format/version, and structurally
   valid; do not trust runtime guesses based on field names or hash lengths.
   No implicit `ctx:` or `fp:` lookup or aliasing.
2. The witness separately establishes the historical final-served pair,
   deployment/cache generation and observation provenance, and the current
   authenticated host authorizes that exact pair. Matching a predicted pin,
   a usage total, a shared model name, or a legacy invalidator by itself is
   insufficient. Preserve only evidence actually compatible with the new
   canonical context. Recorded decisions cannot be promoted to delivered
   outcomes; no unsupported inference of warm cache, current provider TTL, or
   provider cache persistence.
3. Refuse unknown/future/ambiguous wall times, expired sessions and unknown
   lifetimes. Legacy `expires_in` is a signed age (negative for a future
   expiry), not a positive duration. With independently trusted elapsed
   downtime and conservative clock uncertainty, the new maximum remaining
   lifetime must be at most
   `max(0, -expires_in - elapsed - uncertainty)`, clipped by operator limits;
   zero means refuse. Add elapsed age to pin/switch/last-seen age evidence.
   Never use an insertion that refreshes idle TTL. Repeated imports and
   subsequent restart must not revive or extend the first cutover deadline;
   the current legacy/canonical snapshot lifetime rebase is not sufficient
   to promise that guarantee.
4. Source and new canonical output must be distinct verified locations
   (including aliases), under local single-writer ownership. Dry-run first;
   never mutate, overwrite, delete or relabel the legacy snapshot. Do not
   silently discard unsupported sections through a read/rewrite in another
   runtime. Leave incompatible pairs, counters, health and fingerprint
   data in the preserved original; a subset transfer is not a complete
   snapshot handoff. Record/report which fields were retained or refused
   without exposing prompt text or session IDs.
5. Require independent tests for an evidence-backed positive example and
   refusal on the counterexamples above, tenant/runtime/namespace/key/pair
   mismatch, unavailable source evidence, expiry/clock rollback, repeated
   import, restart, existing target conflict, unsupported fields/datatype,
   and failure/rollback with source bytes unchanged. Until then start a
   fresh canonical session; retaining a literal explicit key does not
   require importing its learned history.

## Reproduce (no credentials, provider, or network)

With the repository's existing Node tooling available:

```sh
(cd npm/llmrouter && npm run build)
python -IB llmrouter/scripts/legacy_migration_limits.py
```

This is a diagnostic for the current SDK limits, not a permanent assertion
that those limitations should never improve. Re-review it as the snapshot
format evolves. The existing
`python -IB llmrouter/scripts/sidecar_canonical_identity.py` (loopback only)
verifies actual CLI restart behavior, raw request rejection and non-destructive
mismatched-snapshot refusal separately.
