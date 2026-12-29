# Detached authoritative affinity scoring (trusted SDK)

The [authoritative affinity coordinator](authoritative-affinity-coordinator.md)
commits session state only on fresh, eligible host-attested final delivery.
Its planner can now consume a previously recorded private session through
`PolicyEngine.decide_detached(req, snapshot, now=None, at_utc=None)` (Python)
or `engine.decideDetached(req, snapshot, now?, atUtc?)` (Node).
This is a standalone library seam, not a new HTTP endpoint or a gateway
integration. Ordinary stateful and stateless routing retain their behavior.

## Private planner contract

Use the same configured canonical-v2 namespace for the request and engine,
a nonempty exact eligible pair allowlist, and the coordinator's derived
opaque session key. In a coordinator `select(ctx)` callback, replace the
request's explicit `session_id` with the value of `ctx.session_key` after
removing its leading `sid:`; the resulting sticky key must have the internal
form `sid:aff2:<64 lower-case hex>`. The callback passes `ctx.session` (a
detached copy, or None/null on bootstrap) as the snapshot. Application and
invalidator fingerprints must be computed by the trusted host/runtime from the
same request before issuance; changing the opaque session ID does not change
their canonical content identity. Do not trust a caller-supplied session
snapshot, fingerprint, or namespace. The format and validation of the
internal key are not an authentication or authorization boundary. These
functions are for the trusted coordinator callback.

When present, the snapshot must match the request's internal key and
canonical invalidator hash (including control role/content and application
identity), be live in the same monotonic time domain, and have a valid
recorded-turn count, timestamps and EWMA accumulators. Legacy lookup-count
baselines, changed canonical context, different keys, invalid/missing
identity or allowlists, and expired or inconsistent snapshots are rejected
before scoring. The method copies the validated session state, so any Rule F,
migration or stranded bookkeeping in ordinary scoring affects only a scratch
copy; there is no mutate-then-rollback window.

This detached path:

- Uses the same route economics, exact-pair checks, cache estimates, migration
  horizon, quality model and TTL recommendation as the decision engine.
- Uses configured static profiles, declared workload and structural/default
  inference via the built-in resolver, with **no** fingerprint reads/writes,
  observations, or custom classifier invocation. A previously registered
  fingerprint is not consulted and a custom classifier may not run.
- Reads eligible known backend health, saturation and half-open slots, but
  neither creates health records nor claims canaries or increments requests.
  Missing health is ineligible. The host must serialize fleet/health changes
  against scoring if it requires a coherent live view; this is not a health
  reservation transaction.
- Never touches the live engine/router session store, increments a decision
  counter, records a turn, changes a pin, extends TTL, records cost/usage,
  calls a provider, or writes traces. No engine state is restored afterward.
  The normal Decision is still a recommendation; do not call legacy
  `note_decision` / `recordDecision` on these results.

The coordinator and scorer must share a monotonic time domain (defaults
align in each runtime); when testing with a synthetic clock pass that same
timestamp to the scorer. The coordinator eventually commits only from the
actual final served event, not from the returned recommendation. If a later
detached plan recommends a different pair, the existing unchanged-pin rule
still forbids automatic repinning on a mismatching final.

## Verified synthetic next-plan behavior

The matched Python/Node regression uses a long system prefix, exactly
`gpt-mini-class@openai`, and two synthetic successful final deliveries with
800 cache-read and 1,200 explicit cache-miss tokens each. At the second
recorded observation, EWMA sample mass is 0.51, above the existing 0.5
measurement threshold. The third plan consumes the measured ~0.4 hit rate
instead of the workload prior ~0.942. With this fixture's bundled rates,
the modeled candidate cost changes from **$0.001731225** to
**$0.002462925**, while the pinned-pair affinity bonus becomes ~0.4
(first plan: 0). The higher estimate is correct: real observations disproved
the more optimistic prior. These fixture quotes are **not** provider bills
or a claim of market savings. Repeated previews, forced migration previews,
and failed final delivery do not modify the prior recorded state.

The old stateless scorer intentionally retains its former classifier and
no-session semantics; this explicit new mode does not change existing HTTP
behavior. A future dedicated private capability must wire the trusted
host and coordinator to this scorer and prove actual next-request learning;
this module alone is not a deployed learning loop.

For the separate trusted in-process latency-only opt-in, see
[trusted latency snapshots](trusted-latency-snapshot.md). The original detached
method and private HTTP capability do not accept external observation fields.
