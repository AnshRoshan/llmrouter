# Private authoritative affinity-v2 HTTP prototype

This separately enabled mode closes the local, process-memory cache-affinity
feedback loop around **authoritative delivered attempts**. It is not the
session-stateless `/decide/v2` protocol, a durable or multi-tenant gateway, or
proof of real provider-cache savings. The gateway still owns authentication,
tenant/session ownership, eligible deployments, provider execution, actual
usage and which successful response was delivered.

## Enable an isolated sidecar

Both current source CLIs support the same private mode:

```bash
python -m llmrouter serve --host 127.0.0.1 --port 8787 --token '<strong-private-token>' \
  --identity-scheme canonical-v2 --identity-namespace '<operator-owned-pool>' \
  --authoritative-affinity-v2
# Node: npx llmprism serve (same flags)
```

Only a literal `127.0.0.1` or `::1` bind is accepted. A colocated trusted
gateway or deliberate authenticated local transport is required; do not
expose the endpoint directly to clients. The bearer token is mandatory even
on loopback. Use a dedicated instance for one trusted tenant/pool;
`--state` (even an empty path), `--outcomes-v2`, and a reused session engine
are forbidden. There is no legacy v1 decision/feedback, stateless v2
decision/feedback, or legacy `/stats`, `/metrics`, or `/ui` in this mode.
Those routes remain available in their original modes, not here.

The private mode exposes only:

| Method/path | Meaning |
|---|---|
| GET /healthz | Authenticated liveness, fleet size and capabilities |
| POST /decide/v2/affinity | Reserve one pending logical request and score an optional detached session |
| POST /feedback/v2/affinity | Record one actual upstream attempt; never update a pin |
| POST /feedback/v2/affinity/final | Authoritative request delivery, release reservation, optionally update private live affinity |

Require the same-response capability header to contain **all** of:
`authoritative_affinity_v2`, `canonical_identity_v2`, `allowed_pairs_v1`.
The health endpoint advertises the same tokens. There is no stateless
`outcomes_v2` or `outcomes_final_v2` proof in this mode. Do not fall back to
an older route/protocol when capability proof is missing.

## Plan contract

`request_id` must be an opaque visible ID of 1–128 ASCII characters from
`[A-Za-z0-9._:-]`. `session_ref` must be a lower-case 64-hex HMAC derived by
the **trusted gateway** from the verified tenant and stable, owned explicit
session ID. Its hexadecimal shape is not proof of ownership; do not accept
one supplied by a client. Do not substitute a per-request random ID for a
real session, send raw tenant/session/client IDs, or let request fields
select the trusted coordinator scope or operator namespace.

The body has exactly the supported routing fields:
`messages` (objects with only `role`, `content`), `workload`,
`agent_profile`, `tools`, `retrieved`, `tags`, `constraints`,
`expected_turns`, `expected_gap_s`, `expected_generation_s`, plus
`request_id` and `session_ref`. Only the existing modelled constraint fields
are accepted; `constraints.allowed_pairs` is mandatory and must map to an
eligible nonempty exact model/backend candidate set. Empty denies every
route. Batch, preceding-use feedback, scope, raw IDs, generation refs,
caller-supplied digests and identity overrides are not supported.

Send only content/controls that the canonical-v2 contract can represent;
the gateway must decline unsupported provider-specific transformations or
cache controls rather than silently discard them. The sidecar derives the
canonical application/invalidator digests itself from the normalized request.
It never stores the raw request in the coordinator. Existing live sessions
with changed application, control role/content, tool schema or invalidator
identity return `session_identity_mismatch`. Use a different legitimately
owned reference or wait for expiry; do not carry old EWMA silently.

A successful plan contains the normal ranked candidate and route evidence
(including candidate `affinity`, estimated `cost_usd` and selected pair),
`request_id`, an opaque `decision_id`, and:

```json
{"session_learning":true,"learning_applied":false,"reused_session":false}
```

`session_learning:true` means this protocol is enabled, **not** that a plan
changed state. `reused_session` means a known live session was provided as a
detached scoring snapshot; it is not proof of a cache hit, a provider call
or a successful repin. No internal sticky or session key is returned. The
gateway must revalidate the recommended exact pair against its authorization
and current inventory before dispatch. A reservation is one pending logical
request per session. A second concurrent request is `session_busy`; a
duplicate request ID is `request_already_issued`. A lost plan acknowledgement
is **not** an idempotent plan replay: do not re-execute or blindly reissue it.

## Actual attempts and final delivery

The attempt and final request fields are identical to the explicit
[stateless outcome ledger wire](sidecar-wire-contract.md#opt-in-explicit-outcome-feedback-v2-session-stateless-prototype).
Use the private affinity paths instead. Each actual attempt includes unique
opaque `event_id` and `attempt_id`, its exact actual authorized pair, outcome,
and optional disjoint normalized usage counters and latency. The response is
exactly:

```json
{"replayed":false,"learning_applied":false}
```

A replay has `replayed:true`. An attempt alone never bootstraps, records a
turn, learns, or refreshes a session. The known, successful actual attempt
identified by the final's `served_attempt_id` is the **host-attested
delivered winner**; failed/cancelled finals omit it. The final response is:

```json
{"replayed":false,"status":"bootstrapped","turn_recorded":true,
 "session_created":true,"learning_status":"applied","learning_applied":true}
```

- `bootstrapped`: first authoritative successful delivery initializes the
  previously absent session on the actual authorized pair, not the plan.
- `recorded`: a fresh successful final on the unchanged existing pin
  increments the recorded turn and refreshes its private idle TTL.
- `route_mismatch`: a valid final winner on a different pair is recorded in
  the ledger but cannot repin, refresh or learn the existing warm session.
- `not_succeeded`, `stale_generation`, `expired_session`,
  `session_changed`, `ambiguous_winner`, `replayed`: no new session mutation.

Learning statuses are `applied`, `missing_usage`, `missing_cache_misses`,
`no_cache_observation`, or `not_applied`. Only `applied` means an observed
cache EWMA changed. The policy retains its prior while EWMA weight is below
0.5 (two ordinary 0.3-alpha samples), then consumes the learned estimate on
subsequent plans. Missing or unusable cache data can still allow a verified
same-pair successful delivered turn. Use non-additive `cache_miss_tokens`
when known; positive actual writes are the backward-compatible miss
observation when that field is absent. Do not infer misses from ordinary
input tokens. A replay reports no new mutation, not delivery certainty.

All successful feedback includes the capability proof. Wrong token is
401; malformed or unsupported requests are 400; unknown/expired decision
receipts and unavailable paths 404; conflicts, busy sessions, duplicate
logical request, unauthorized winner or identity drift 409; no eligible
route 422; capacity or invalid coordinator clock 503. No provider call or
billing is performed by this sidecar.

## Bounds, restart and verification

Defaults mirror the [coordinator bounds](authoritative-affinity-coordinator.md).
Configure `--affinity-session-ttl-s`, `--affinity-pending-ttl-s`,
`--affinity-decision-ttl-s`, `--affinity-max-sessions`,
`--affinity-max-pending`, `--affinity-max-decisions`, `--affinity-max-pairs`
and `--affinity-max-attempts`. Pending TTL cannot exceed ledger decision TTL.
Live reservations/state are bounded and not evicted to admit new work.
Defaults of 1,024 ledger decisions over 3,600 seconds cap sustained unique
decision admission at approximately 0.28/sec after the initial burst. Size
deliberately for the peak request rate × ledger retention plus burst margin.
This is a prototype, not a production throughput claim.

Send attempts and finals to the **same process** that accepted the plan;
restarting it loses the private affinity state and all receipt deduplication.
There is no persistence, cross-replica learning, exactly-once durability,
global billing, quality training, or automatic repin.

The actual CLI regression also sends complete plan/final requests while its
synthetic client deliberately discards the response (never reads it).
A matching accepted local trace row is a test barrier, not delivery proof.
With two live sidecars sharing the test token/namespace, a lost plan retry
on its owning process is refused as duplicate; the identical request at the
other process issues a different decision, **not** safe failover. A final
receipt replay at its owner reports no new application and retains the
single-sample next-decision quote. A separately acknowledged second matching
zero-hit sample moves the quote to measured zero, ruling out no learning on
the initial receipt. The other process refuses that receipt as unknown and
remains cold. All attempts are synthetic; no provider is
dispatched. This checks acknowledgement loss and process scope in current
HTTP behaviour, not packet loss, shared storage, or an atomic crash-recovery
claim (#121).

The optional trace
emits only accepted opaque IDs, exact routes, normalized attempt usage and
final receipt statuses. It never copies usage into a final row or logs
raw prompts, session references, internal keys or identity digests, even
when the normal trace-redact flag is absent.

The actual dual-CLI synthetic test
`llmrouter/scripts/sidecar_authoritative_affinity.py` exercises a cold plan,
authoritative delivery on an actual alternate hedge, subsequent delivered observations and the measured affinity/cost, and isolation across mismatched, missing,
expired, replayed and undelivered outcomes. It requires no provider keys or
paid calls. A changed quote under synthetic usage is correctness evidence,
not an independent real-world savings or quality benchmark.
