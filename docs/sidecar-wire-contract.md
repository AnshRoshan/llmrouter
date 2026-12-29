# HTTP router sidecar contract

This is a decision service, not an execution gateway. Deploy a private,
authenticated sidecar next to Bifrost, LiteLLM, or another gateway. The gateway
owns upstream credentials, model and backend entitlements, safety policy,
request execution, retries, billing and tenant limits. Never expose this
decision API on a public interface or send provider keys to it.

## Transport limits

Both CLIs default to `--max-connections 256` admitted HTTP sockets and
`--read-timeout-s 15` seconds for receiving headers and body. Adjust both for
the expected private gateway workload (positive integer connection cap up to
65,536 and finite timeout between 0.05 and 3600 seconds). Excess connections
are closed before worker/handler admission; a Python decision-concurrency
limit can still return 503 after admission. The absolute receive deadline
covers slow byte-drip clients as well as idle ones; it is not a cancellation
deadline for CPU scoring. Timed-out sockets may close rather than return a
JSON error. Incomplete, malformed, oversize (>10 MiB), over-nested (>128
JSON object/array levels, including ignored fields), or non-UTF-8 request
bodies are rejected before decision/feedback state mutation. The nesting
limit applies to all HTTP payloads before JSON decoding in both runtimes;
brackets within quoted strings do not count. Python requires
one explicit Content-Length header and does not accept chunked uploads; Node
also bounds supported chunked bodies. Never treat admission/transport failure
as authorization to execute an unvalidated model/backend pair. Tune gateway
timeouts and operate behind a private authenticated network boundary.

## Current contract: `POST /decide`

A caller provides a routing payload such as:

```json
{
  "request_id": "request-52",
  "session_id": "opaque-tenant-scoped-session",
  "messages": [{"role": "user", "content": "Example request"}],
  "workload": "chat",
  "constraints": {"allowed_models": ["gpt-mini-class"]},
  "observed_usage": {
    "input_tokens": 800,
    "output_tokens": 70,
    "cache_read_tokens": 200,
    "cache_write_tokens": 0,
    "cache_miss_tokens": 800
  }
}
```

The optional `request_id` is a visible ASCII string of 1–256 characters or a
JSON safe integer; an empty string or null has no correlation ID. A successful
single response echoes it as `X-Request-Id`. The chosen
`(model_id, backend_id)`, cache TTL instructions, and ranked candidates are a
**plan**, not evidence that an upstream request ran. A gateway must revalidate
the exact selected and fallback pairs against its own authoritative policy and
actual provider/model mappings before execution. In v1, omitted and empty
`allowed_models` both mean no model restriction: do not send an empty eligible
set expecting denial. A compatible sidecar advertises `allowed_pairs_v1` in `GET /healthz`
`capabilities` and sends `X-LLMRouter-Capabilities: allowed_pairs_v1` on
successful decisions. The executing gateway must check the exact token in
this comma-delimited **same-response** header to avoid mixed-version replica
races: discovery alone is not sufficient. A configured compatible gateway
may supply the optional
`constraints.allowed_pairs` array of exact objects, for example
`[{"model_id":"gpt-mini-class","backend_id":"openai"}]`.
Omission preserves legacy behavior; `[]` permits no route (422); null,
malformed IDs, and unknown model/backend mappings return 400 before scoring.
This list intersects the other constraints; it never widens them. A backend
or model revoked from the list cannot be picked by sticky affinity, overflow
or retry. If the selected exact pair changes, prior-pair cache observations
do not transfer. Continue to revalidate actual exact pairs in the executing
gateway: sidecar capability negotiation is not gateway authorization.

Legacy `observed_usage` has these precise semantics:

- Report the prior **completed upstream turn** for an already-known session,
  only when its actual execution pair was the previous planned pair. Do not
  fabricate usage for an unknown session, a failed route, a fallback to another
  pair, a speculative decision or an ambiguous/concurrent turn.
- Input, cache-read and cache-write counters represent **disjoint billing
  buckets**. For a provider returning inclusive prompt tokens, subtract
  billed cached reads and billed writes before supplying ordinary
  `input_tokens`; do not send the inclusive total as well as those buckets.
  Existing clients that sent inclusive totals must normalize them.
- Optional `cache_miss_tokens` describes the missed portion for cache learning,
  not another billed bucket. If omitted, the sidecar uses
  `cache_write_tokens` for the miss denominator. Explicit zero is meaningful.
  Optional `cache_write_1h_tokens` is a subset of cache writes, not additive.
  Unknown write-tier splits are priced at the card's default tier.
- Counters must be non-negative JSON safe integers. Omitted/null legacy
  counters default to zero; absent/null/empty `observed_usage` means no
  observation. The 1h write subset cannot exceed total writes.
- The prior session must still be live when feedback is accepted. Missing or
  expired prior state contributes unpriced diagnostic coverage only, does not
  renew the expired pin or train its cache affinity, and the next successful
  decision starts a new session. The existing legacy lookup expires after (not at)
  the deadline; a zero deadline remains the older no-deadline sentinel.
- Each accepted observation is folded into the prior session's EWMA once
  before the next decision. This is **not exactly-once delivery across HTTP
  retries**: the v1 observation has no unique outcome ID. Do not retransmit it
  on a speculative or ambiguous retry, and serialize learning per session.
- A known Rule F invalidator change scores that decision cold and discards the
  prior identity's measured cache-hit history, even on the same pinned pair.
  The preceding attributable usage is still processed first under existing
  billing/coverage rules.
  Later plans use the ordinary prior until enough new compatible observations
  arrive; that prior is not proof of cache residency. An older session with no
  invalidator fingerprint retains its existing baseline-adoption behavior.
  Legacy feedback has no request generation or cache-identity proof: it cannot
  detect an old-frame report arriving out of order. Report only the immediately
  preceding attributable turn as above, never an older or ambiguously
  attributed observation.
- Trace cost is modeled from configured price cards, not a provider invoice.
  Cache-miss learning metadata does not add cost. Enable appropriate trace
  redaction and retention controls; sidecar input and logs may be sensitive.

The batch form is `{"requests": [payload, ...]}` (1–256 items); it returns
`{"decisions": [decision, ...]}` in input order. Both runtimes preflight
payload shapes and usage counters for the complete batch before updating state.
Malformed requests return 400; no eligible selection returns 422. The Node
v1 sidecar returns bounded, explicit validation guidance or a generic
`{"error":"internal error"}` (500) for unexpected decision or persistence failures,
rather than returning internal exceptions, paths or stack traces. A batch is
not a storage transaction. A 422 or internal failure from a later item can leave the successful
prefix's decision, feedback, and durable snapshot effects in place. Do not
replay the whole batch to recover from an ambiguous response. Each successful
row is saved when the sidecar has a configured state file.

Session identity: supply a **tenant-scoped opaque stable session ID** rather
than user text or an API key. Do not depend on inferred `ctx:`/`fp:` keys or
invalidator hashes across Python/Node handoffs. The v1 runtimes use different
digest algorithms; old snapshots cannot be blindly re-keyed. Keep a session on
its original sidecar runtime until the opt-in identity migration in #8 is
designed. Distributed routing and state synchronization are separate work.

## Opt-in explicit outcome feedback v2 (session-stateless prototype)

The separate experimental [private authoritative affinity-v2 mode](authoritative-affinity-http.md)
uses distinct authenticated paths and capabilities; this section describes
only the unchanged session-stateless endpoints.

The v1 feedback convention is too weak for provider failover, hedges,
out-of-order requests, late completion and retries. The initial v2 HTTP
prototype validates per-attempt outcomes and authoritative final-served
results through the bounded ledger in
`GATEWAY-OUTCOMES.md`. It is deliberately **off by default**, and is not a
production replacement for v1 cache affinity.

Start a private, authenticated single-gateway instance: for either CLI,
`llmrouter serve --token <gateway-secret> --outcomes-v2` (Python invocation
may use `python -m llmrouter serve`). The bearer token is required even on
loopback when v2 is enabled. Terminate protected transport at the deploying
gateway/network boundary; use one process/trust domain and do not share the
credential with untrusted tenants. The ledger scope derives from server
authentication, never a caller-supplied scope or tenant field.

When enabled, both health and same-response capability header advertise
`outcomes_v2` and `outcomes_final_v2`. Verify the relevant exact token on
the current successful response (not health discovery alone) if replicas
may run mixed versions. Use `POST /decide/v2` (single routing payload, explicit
`constraints.allowed_pairs`, 1–128 character opaque string `request_id`
containing only ASCII letters, digits, period, underscore, colon and hyphen).
No batch, legacy `observed_usage`, or client-controlled scope may be included.
All v2 endpoints require strict UTF-8 JSON: duplicate object keys anywhere in
the raw body (including escaped spellings of the same key), nonfinite numeric
constants, numbers that overflow to infinity, and more than 128 nested
JSON object/array levels are rejected before a plan,
ledger receipt or trace record is created. Malformed v2 JSON returns a generic
400 error without input excerpts. The legacy v1 parser retains its historical
duplicate-key behavior for compatibility; do not intentionally send ambiguous
payloads in either version.
The server replies with the normal plan plus a router-generated `decision_id`,
`request_id`, and `session_learning: false`. It uses only the actually returned
candidate pairs as the ledger's authorized set; do not execute a filtered-out
pair even if it appeared in the submitted constraint. Empty or impossible sets
are unroutable (422). Nonempty valid plans may still fail on ledger capacity
(503); never interpret that as permission to dispatch an untracked route.

This prototype is session-stateless: v2 scoring does not read or pin v1
session affinity or fingerprint history, or write v1 session/fingerprint state,
cache EWMA, health or cost. V1
routing/learning is unchanged. Do not replace v1 with v2 for sticky session
traffic until the final-served result is wired to a trusted session-generation
guard and actual cache learning. Finalization records authority only; it
does not apply the library's guarded learning primitive. The ledger stores
only its bounded opaque plan, terminal attempt records and final reservation.
Opt-in trace rows for v2 contain minimal `outcome_plan`, `outcome` and
`outcome_final` fields (no prompts or credentials); trace
persistence is best-effort, not durable settlement.

Operator flags on both runtimes: `--outcomes-ttl-s` (default 3600),
`--outcomes-max-decisions` (1024), `--outcomes-max-pairs` (64), and
`--outcomes-max-attempts` (16). Issued decisions remain resident for the full
TTL, so the default sustains only about 0.284 new decisions/sec at steady state
even if every attempt rapidly completes. Size retention for peak new decision
rate times TTL plus burst margin; include retransmissions of the plan call.
Capacity limits are operational, not performance claims. Re-issuance of a
decision request is not idempotent: retain the returned decision ID instead
of blindly replaying the plan call. See the ledger documentation before
increasing capacity, and deploy a durable shared transaction for stronger
guarantees.

1. After an opt-in v2 decision, the router returns an opaque
   `decision_id` to the gateway and stores, within the authenticated scope,
   its `request_id`, planned pair, allowed exact pairs and expiry. Stateless
   HTTP issuance omits the library's optional learning reference. Do not
   store the supplied prompt, authorization header
   or provider key in this ledger.
2. The gateway submits one terminal outcome per actual upstream attempt to
   `POST /feedback/v2`. It retries a feedback event with the same ID and
   identical normalized content, rather than creating a new event on retry.

```json
{
  "request_id": "request-52",
  "decision_id": "opaque-router-issued-decision-id",
  "event_id": "unique-gateway-feedback-id",
  "attempt_id": "opaque-upstream-attempt-id",
  "actual": {"model_id": "gpt-mini-class", "backend_id": "openai"},
  "outcome": "succeeded",
  "usage": {
    "input_tokens": 800,
    "output_tokens": 70,
    "cache_read_tokens": 200,
    "cache_write_tokens": 0,
    "cache_miss_tokens": 800
  },
  "latency_ms": 1200
}
```

`outcome` is one of `succeeded`, `failed`, or `cancelled`. The actual
pair is required regardless of success. Usage is optional where the provider
does not supply trustworthy counters; if present, the four billing counters
are required and the non-additive optional metadata follows the v1 units.
Latency is optional and finite/non-negative. Never infer zero cost from
missing usage, or classify a transport failure as bad model quality.

The original planned pair is looked up from the router's issued decision, never
trusted from feedback. Feedback is scoped to the authenticated caller, decision,
and authorized actual pair. Each upstream attempt is tracked separately.
A retry/hedge may produce multiple successful upstream attempts: none alone
proves which result reached the client. Do not re-pin session affinity or train
quality from success alone. Final-served attribution below is explicit
gateway evidence, but session learning additionally needs a generation guard
bound to the actual session and its ordering.

An accepted unique gateway event returns 200 with `replayed: false` and
`learning_applied: false`;
identical event retransmission in the same scope returns 200 with
`replayed: true`, `learning_applied: false` and does not emit a second attempt trace row. Repeated event/attempt IDs
with conflicting content, unauthorized actual pairs, or request-ID mismatch
return 409. Malformed payloads return 400; unknown, expired or wrong-scope IDs
return 404 without exposing another tenant's state. A bounded ledger must
reject new decisions with 503 at capacity instead of evicting unsettled
decisions silently. Idempotence is only as durable as the ledger: the initial
in-process ledger has a fixed retention TTL and loses outstanding
decisions/deduplication on restart (reject IDs not known in the new process).
Production exactly-once settlement across replicas/restarts requires an
explicit durable transaction, not a claim made by this contract.

No raw prompts, completions, provider error strings, API keys, authentication
headers or personal identifiers belong in the outcome payload or ledger.
Log only bounded structured event/error codes and opaque correlation IDs.


### Authoritative final-served receipt (still no learning)

After observing actual delivery of a request, submit one terminal result to
`POST /feedback/v2/final` on the same authenticated, enabled sidecar.
The capability `outcomes_final_v2` is separate from attempt feedback; clients
must not assume an older `outcomes_v2` server accepts final events.

```json
{
  "request_id": "request-52",
  "decision_id": "opaque-router-issued-decision-id",
  "final_event_id": "unique-gateway-final-id",
  "outcome": "succeeded",
  "served_attempt_id": "opaque-upstream-attempt-id"
}
```

The trusted gateway must report the actual result delivered, not infer success
from any upstream completion. `succeeded` requires an already accepted
successful attempt on this exact decision. For failed/cancelled delivery omit
`served_attempt_id`; do not invent a winner even if an upstream hedge
succeeded. No route, usage, response, scope, or error body fields are accepted
from a final event. The server resolves the actual pair from the already
recorded attempt, not a newly claimed pair.

A fresh final receipt returns `{"replayed":false,"learning_applied":false}`;
exact replay returns `{"replayed":true,"learning_applied":false}` without a
second final trace. Conflicting final IDs or a second different final result
for the same scoped request return 409. A final received before its successful
attempt report returns `served_attempt_not_found` (409) without reserving the
final ID; retry that same event once the attempt arrives. A failed/cancelled
attempt cannot be a served success. Late attempt reports can be accepted
individually, but cannot change the authoritative final result. Unknown,
expired, wrong-scope or post-restart decisions return 404; malformed final
shape returns 400. The process-local ledger's TTL, replay and capacity
limitations remain unchanged.

Only fresh accepted final events emit an `outcome_final` trace record with
final correlation IDs, outcome, planned pair, and (on delivered success) the
recorded actual pair and served-attempt event ID. Usage/cost is **not repeated**
from the attempt trace. No prompts, responses, credentials, session identifiers
or learning references are included. The initial v2 HTTP adapter is still
session-stateless; neither a final receipt nor a replay changes session
affinity/cache EWMA, fingerprints, health, quality or legacy cost counters.
The separate guarded-affinity library is not called by this route. Never
treat receipt acceptance as proof of durable settlement or automatic learning.
