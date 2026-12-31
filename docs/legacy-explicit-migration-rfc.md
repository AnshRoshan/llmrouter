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

## Read-only source inventory for an operator

Before pursuing the historical witness in the acceptance contract, an
operator can inspect a quiesced, immutable copy of the original legacy
snapshot. This optional CLI reads one local file, creates no destination
snapshot, never calls restore/save and performs no routing, network operation,
or migration:

```sh
python -ISB llmrouter/scripts/inspect_legacy_snapshot.py legacy-state.json
```

It emits the SHA-256 and size of the exact bytes read, aggregate counts of
literal `sid:`, `ctx:`, `fp:` key forms and other keys, and their declared
signed-expiry classes. A key's form is not evidence of tenant ownership or
valid historical input. Negative `expires_in` is future **at save time**
only, positive is expired at save time, zero with the explicit
`expires_at_set: true` marker is due at save time, and zero/missing/null
without that marker is unknown or unset. The report also counts the common
health/fingerprint sections and optional pair/counter sections (absent is
null, present empty is zero). Additional top-level sections are counted,
not exposed or rewritten. It never guesses the original writer from those
sections. Neither source contents, key names, provider names, stored error
strings nor path names are included in the report or failure diagnostics.

The inspector accepts up to 16 MiB of regular-file UTF-8 JSON, rejects
duplicate decoded keys, invalid Unicode/nonfinite numbers, ambiguous
legacy identity headers, malformed inspected sections or expiry markers and
excessive nested depth. It requires a finite nonnegative declared
`saved_wall` and a sessions map. This is a **limited source inventory**,
not a complete snapshot validator or a guarantee that a runtime will restore
it. It validates neither historical cache identity nor the content of every
state field. File-size/mtime changes during a read are refused; use an
immutable copy, since these checks do not authenticate the writer or establish
a coherent snapshot during arbitrary concurrent updates.

If the source was independently pinned and elapsed downtime/clock uncertainty
were independently established, supply them explicitly (whole seconds,
rounded up conservatively):

```sh
python -ISB llmrouter/scripts/inspect_legacy_snapshot.py legacy-state.json \
  --expected-sha256 EXACT_LOWERCASE_64_HEX_SOURCE_DIGEST \
  --declared-elapsed-s 3500 --clock-uncertainty-s 99
```

The clock parameters are paired; omitting both leaves the window unknown.
The tool does not consult the current clock or treat the snapshot's own
`saved_wall` as trusted. For explicit-key rows with a future deadline at
save time only, it reports counts with positive/zero whole-second conservative
bounds and the maximum such remaining window. It floors the smaller of the
exact source-number lifetime and its SDK binary64 lifetime, subtracts the
declared elapsed and uncertainty, and clips at zero. A positive bound means
only that the declared arithmetic has not ruled the row out on time; it does
not establish that the row survived, a cache remained valid, or the row can
be imported. The tool never emits an eligible-session list or a target
snapshot. Every report says `warm_import_authorized: false`.

The checked-in [Python](../llmrouter/tests/fixtures/legacy-inspection-python.json)
and [Node](../llmrouter/tests/fixtures/legacy-inspection-node.json) fixtures
are synthetic actual `take_snapshot` / `takeSnapshot` output from the same
fixed-clock history as the offline diagnostic above (two recorded predictions,
fabricated cache observations, no provider calls; Python also has a learned
pair/counter section). Both declare 3,600 seconds remaining at save time.
The example elapsed/uncertainty leaves a one-second bound; raising uncertainty
to 100 seconds leaves zero. Both retain unknown writer provenance in the
inspection, and neither authorizes warm import. The fixtures bind exact
bytes across platforms; tests cover malformed/refused inputs, absent
sections, partial/unknown deadlines, exact decimal rounding, and immutable
source bytes.

## Reproduce (no credentials, provider, or network)

With the repository's existing Node tooling available:

```sh
(cd npm/llmrouter && npm run build)
python -IB llmrouter/scripts/legacy_migration_limits.py
```

This is a diagnostic for the current SDK limits, not a permanent assertion
that those limitations should never improve. Re-review it as the snapshot
format evolves. The existing
`python -B llmrouter/scripts/sidecar_canonical_identity.py` (loopback only,
with the Python SDK installed or its source on `PYTHONPATH`) verifies
actual CLI restart behavior, raw request rejection and non-destructive
mismatched-snapshot refusal separately.
