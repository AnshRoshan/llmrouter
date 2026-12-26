# HTTP router sidecar contract

This is a decision service, not an execution gateway. Deploy a private,
authenticated sidecar next to Bifrost, LiteLLM, or another gateway. The gateway
owns upstream credentials, model and backend entitlements, safety policy,
request execution, retries, billing and tenant limits. Never expose this
decision API on a public interface or send provider keys to it.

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
- Each accepted observation is folded into the prior session's EWMA once
  before the next decision. This is **not exactly-once delivery across HTTP
  retries**: the v1 observation has no unique outcome ID. Do not retransmit it
  on a speculative or ambiguous retry, and serialize learning per session.
- Trace cost is modeled from configured price cards, not a provider invoice.
  Cache-miss learning metadata does not add cost. Enable appropriate trace
  redaction and retention controls; sidecar input and logs may be sensitive.

The batch form is `{"requests": [payload, ...]}` (1–256 items); it returns
`{"decisions": [decision, ...]}` in input order. Both runtimes preflight
payload shapes and usage counters for the complete batch before updating state.
Malformed requests return 400; no eligible selection returns 422; a batch is
not a storage transaction. A 422 from a later item can leave the successful
prefix's decision, feedback, and durable snapshot effects in place. Do not
replay the whole batch to recover from an ambiguous response. Each successful
row is saved when the sidecar has a configured state file.

Session identity: supply a **tenant-scoped opaque stable session ID** rather
than user text or an API key. Do not depend on inferred `ctx:`/`fp:` keys or
invalidator hashes across Python/Node handoffs. The v1 runtimes use different
digest algorithms; old snapshots cannot be blindly re-keyed. Keep a session on
its original sidecar runtime until the opt-in identity migration in #8 is
designed. Distributed routing and state synchronization are separate work.

## Proposed explicit outcome feedback v2 (not a served HTTP endpoint yet)

The v1 feedback convention is too weak for provider failover, hedges,
out-of-order requests, late completion and retries. The following is an
explicit opt-in contract for a future sidecar integration. Existing /decide
clients must not assume it is implemented.

1. After a version-negotiated decision, the router returns an opaque
   `decision_id` to the gateway and stores, within the authenticated scope,
   its `request_id`, planned pair, allowed exact pairs, expiry, and a minimal
   learning reference. Do not store the supplied prompt, authorization header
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
quality from success alone; final-served attribution and a session-order guard
require authoritative gateway evidence in a subsequent version.

An accepted unique gateway event returns 200 with `replayed: false`;
identical event retransmission in the same scope returns 200 with
`replayed: true` and must not learn or charge again. Repeated event/attempt IDs
with conflicting content, unauthorized actual pairs, or request-ID mismatch
return 409. Malformed payloads return 400; unknown, expired or wrong-scope IDs
return 404 without exposing another tenant's state. A bounded ledger must
reject new decisions with 503 at capacity instead of evicting unsettled
decisions silently. Idempotence is only as durable as the ledger: the initial
in-process implementation has a fixed retention TTL and loses outstanding
decisions/deduplication on restart (reject IDs not known in the new process).
Production exactly-once settlement across replicas/restarts requires an
explicit durable transaction, not a claim made by this contract.

No raw prompts, completions, provider error strings, API keys, authentication
headers or personal identifiers belong in the outcome payload or ledger.
Log only bounded structured event/error codes and opaque correlation IDs.
