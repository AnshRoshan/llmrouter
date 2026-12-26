# Gateway outcome ledger (v2 foundation)

This is an **opt-in library primitive**. The authenticated, stateless
HTTP adapter is separately enabled with `--outcomes-v2`; see
[the sidecar wire contract](docs/sidecar-wire-contract.md). Existing
`/decide` and legacy `observed_usage` remain unchanged. The gateway flow is
deliberately provider/gateway agnostic:

1. Authenticate the gateway and determine a trusted, stable opaque scope for
   the tenant and authentication context. Do not accept scope from an
   untrusted request body or put keys/credentials in it.
2. Route once, then issue a decision ID with the selected model/backend and
   the exact set of authorized model/backend pairs. The caller must already
   have applied all model, tenant, residency and other hard authorization
   constraints to those pairs. Do not cross-product a model list and a
   backend list.
3. Execute through the gateway. Report one terminal event per actual attempt
   (including failures and fallbacks), referencing the original request ID
   and the router-issued decision ID. Retries of the same report must retain
   the same event and attempt IDs and identical normalized content.
4. Process only a fresh attempt receipt. Replayed receipts are acknowledged
   but not forwarded a second time for per-attempt accounting.
5. Once the trusted gateway knows the final delivered result, finalize the
   request. For success, name the already accepted successful attempt that
   actually supplied the result. A failed or cancelled delivery has no
   winner. A fresh final receipt is the prerequisite for any future guarded
   session-affinity update; it is not itself a learning update.

Python:

```python
from llmrouter.outcomes import OutcomeLedger, RoutePair

ledger = OutcomeLedger()
primary = RoutePair("model-a", "backend-a")
fallback = RoutePair("model-b", "backend-b")
decision = ledger.issue("trusted-scope", request_id="gw-001",
                        planned=primary, authorized_pairs=[primary, fallback])
receipt = ledger.record("trusted-scope", {
    "request_id": "gw-001",
    "decision_id": decision.decision_id,
    "event_id": "event-2",
    "attempt_id": "attempt-2",
    "actual": {"model_id": "model-b", "backend_id": "backend-b"},
    "outcome": "succeeded",
    "usage": {"input_tokens": 2000, "output_tokens": 100,
              "cache_read_tokens": 8000, "cache_write_tokens": 0,
              "cache_miss_tokens": 2000},
    "latency_ms": 72.5,
})
assert receipt.should_forward
```

The npm package exports `OutcomeLedger`, `normalizeFeedbackEvent`,
`normalizeFeedbackUsage` and `feedbackReceiptPayload`. The Node interface is
`ledger.issue(scope, {request_id, planned, authorized_pairs, learning_ref?})`;
`ledger.record(scope, event)` returns the same snake_case decision/event
fields and `replayed` / `should_forward` booleans. The Python receipt's
`to_payload()` and Node's `feedbackReceiptPayload()` produce
`{"replayed": false}` or `{"replayed": true}` for the HTTP adapter, which
also returns `learning_applied: false` in this stateless mode.

## Authoritative final-served selection

Two upstream attempts may both report success, for instance with hedged
requests, but only one may actually serve the request. The opt-in library
operation `finalize` accepts a trusted gateway's final-result selection, not
a prediction derived from the attempt records:

```python
final_receipt = ledger.finalize("trusted-scope", {
    "request_id": "gw-001",
    "decision_id": decision.decision_id,
    "final_event_id": "final-001",
    "outcome": "succeeded",
    "served_attempt_id": "attempt-2",
})
assert final_receipt.should_forward
assert final_receipt.served_attempt.actual == fallback
```

The npm API has the same `ledger.finalize(scope, payload)` call and exports
`normalizeFinalOutcome` and `finalReceiptPayload`. Required final fields:
`request_id`, `decision_id`, `final_event_id`, `outcome`
(`succeeded`, `failed`, or `cancelled`). The `served_attempt_id` must
be present for success and reference a previously accepted successful
attempt under this exact decision; omit it for failed/cancelled delivery.
A final event accepts no new actual route, usage, error, response or prompt
fields. A successful `FinalReceipt.served_attempt` carries the immutable
attempt's recorded actual model/backend and optional provider usage. It is
absent (Node) or `None` (Python) for no-winner delivery.

The final report has a separate ID namespace from attempt events. Identical
normalized replay returns `{"replayed": true}` and does not forward; the
same final-event ID with different content or on a different decision in
the authenticated scope conflicts. A different final event on an already
finalized scoped request also conflicts, including when a gateway issued
another decision for that request. If the winning attempt report has not
arrived yet, finalization is rejected without reserving its ID; retry the
same report once that successful attempt is accepted. A failed/cancelled
attempt cannot serve a success. Late approved attempt reports remain
accepted for per-attempt accounting and cannot change the final result.

The gateway must not claim `succeeded` merely because an upstream attempt
returned successfully: the claim is about delivery. This module validates
correlation and eligibility, not the real-world delivery fact. The separate
opt-in HTTP adapter exposes `POST /feedback/v2/final` with
`outcomes_final_v2` capability. Neither library acceptance nor the stateless
HTTP receipt performs a session, quality, health or billing update.

## Normalized terminal event

- Required: `request_id`, `decision_id`, `event_id`, `attempt_id`,
  `actual: {model_id, backend_id}`, `outcome` (one of `succeeded`, `failed`,
  `cancelled`).
- Optional: `usage`, `latency_ms`. Omit unknown fields; do not invent zero.
  A usage object includes all four nonnegative integer billing counters:
  ordinary uncached `input_tokens`, `output_tokens`, `cache_read_tokens`,
  and actual `cache_write_tokens`. The input/read/write buckets must be
  disjoint; sum them for total prompt tokens. `cache_miss_tokens` is optional
  learning metadata (at least writes, at most ordinary input plus writes);
  `cache_write_1h_tokens` is an optional subset of writes. Neither is an
  additional billing bucket. The counters and their total must fit JSON's
  safe integer range. Latency must be finite and nonnegative.
- Scope, request, decision, attempt, event and final-event identifiers are opaque URL-safe
  ASCII IDs (letters, digits, period, underscore, colon, hyphen; 1–128
  characters). Model/backend names are bounded to 256 UTF-8 bytes and may
  not include control characters or surrounding ASCII spaces. Optional
  `learning_ref` is an opaque router-owned correlation ID, not a raw session
  transcript or credential. No prompts, upstream response bodies, error
  bodies, auth tokens or arbitrary additional fields are accepted.

Stable rejection codes (HTTP status recommendations):

| Status | Code | Meaning |
| --- | --- | --- |
| 400 | invalid_feedback / invalid_plan / invalid_finalization | malformed input, invalid plan or invalid final selection shape |
| 404 | decision_not_found | unknown, expired, or different scope |
| 409 | request_conflict | request ID doesn't match issued decision |
| 409 | unauthorized_pair | actual pair is not in issued allowlist |
| 409 | event_conflict | event ID reused with different normalized content or decision |
| 409 | attempt_conflict | attempt already has a terminal event |
| 409 | attempt_capacity | too many attempts for a decision |
| 409 | final_event_conflict | final event ID reused with different content or decision |
| 409 | request_final_conflict | scoped request already finalized under a different final event |
| 409 | served_attempt_not_found | terminal attempt not recorded on this decision; may arrive later |
| 409 | served_attempt_not_successful | referenced attempt did not succeed |
| 503 | ledger_capacity | all decision slots are still live |
| 503 | ledger_clock_invalid | configured monotonic clock failed or became invalid/backward; no live decisions are expired on this operation |

## Guarantees and limits

The process-local ledger uses fixed, non-sliding TTLs (default one hour),
1024 live decisions, 64 authorized pairs per decision, and 16 terminal
attempts per decision by default. All are configurable. Live entries are
not evicted under pressure. Expired entries and their replay index are
removed on ledger operations. An event ID is unique within a scope across
all live decisions; attempts are unique within each decision. The same
opaque attempt event ID can be reused in a different scope or after expiry.
At most one final reservation exists per authenticated-scope/request ID
while any issuance for that request remains live, even if the original
finalized decision expires first. Reference counts and final IDs are
removed when the last such decision expires; they are bounded by the
number of live decisions, not by historical traffic. Feedback replay for
an expired decision is always rejected even if a sibling decision still
protects the scoped request's final reservation.

### Decision issuance and attempt retries

An `issue` call currently always creates a new decision ID, including when
the authenticated scope and gateway request ID match a prior issuance. It
is **not** an idempotent decision-issuance API. Attempt-ID deduplication is
per decision, not per logical request. If two decisions for one request
report the same upstream attempt ID with different event IDs, both can be
fresh attempt receipts. Do not count those as independent billable attempts.
A stable event ID is still deduplicated across live decisions in its scope.

The gateway must carry the original decision ID and stable event/attempt
IDs through actual execution and retransmission. Do not move an already
executed attempt to a new decision ID or invent an event ID to bypass a
conflict. An uncertain decision-issuance retry should be resolved before
executing upstream; if that cannot be ensured, use an explicitly
non-learning path or durable gateway-side issuance/replay tracking.
Distinct decisions remain separately bounded by the live-decision limit.

The TTL clock is a trusted, process-local monotonic source (seconds).
If an operator supplies a clock that throws, returns an unrepresentable
or non-finite value, or moves backward, the operation fails with 503
`ledger_clock_invalid` before any TTL pruning or acceptance. Existing
dedupe records remain intact; a subsequent valid nondecreasing reading
can resume ledger operation.

### Capacity sizing: prototype, not a high-throughput store

A completed request's decision and event receipts remain resident for the
*entire* TTL because they still protect against replay. The defaults
therefore sustain roughly **1024 / 3600 = 0.284 newly issued decisions per
second** (about 17 per minute), before the process reaches capacity even
when every attempt immediately reports its outcome. Do not interpret the
default limit as 1024 simultaneous requests or as a production RPS claim.

For a conservative fixed-rate workload, size
`max_decisions >= ceil(peak_new_decisions_per_second * ttl_s) + burst_margin`.
Prefer the maximum expected number of distinct decisions in any sliding
TTL-length window, including retries of the decision-issuance call, and
leave headroom. For example, at 1 newly issued decision/s with a one-hour
TTL and a 20% margin, the target is at least 4320 decision slots; this is
only a sizing calculation, not an endorsed memory setting or tested
throughput target. TTL must cover slow in-flight executions plus the
maximum feedback delivery/retransmission delay, measured from initial
issuance. Feedback after expiry fails closed.

An operator exposing this primitive through HTTP should configure all
four bounds explicitly: Python `OutcomeLedger(ttl_s=..., max_decisions=...,
max_pairs=..., max_attempts=...)` or equivalent Node options. Set pair
and attempt caps from the expected permitted fallback chain and maximum
terminal reports. Memory grows with live decisions, stored authorized
pairs and attempt records; measure memory and load before increasing
limits. On saturation, issuance returns `ledger_capacity` (recommended
503), not an untracked route: the integration should reject or apply an
explicit *non-learning* fallback policy and never pretend feedback is
protected. Already-issued live decisions still accept reports/replays.
Do not silently raise the limit, shorten the TTL, or evict live dedupe
records. Use a capacity-tested durable shared ledger/outbox for sustained
production traffic across processes.

Scope is retained only as an in-memory keyed hash; the ledger is not an
authentication or authorization service. It validates a supplied exact pair
against an already authorized set, not against a newly declared gateway
policy. The gateway and sidecar must authenticate transport, constrain
loads, and partition state by tenant as appropriate.

Acceptance is committed **before** returning an attempt or final receipt.
Exactly one caller within the process can receive a fresh receipt for a live
event. A failure or crash in downstream application may permanently lose
that accepted event; retransmission will be acknowledged, not reapplied.
A restart loses the ledger; feedback/finalization for the old decision is
rejected. This is not durable billing, a cross-process idempotency store,
or exactly-once learning.
Use a durable transactional outbox/inbox for stronger guarantees.

No automatic session repinning, learned quality, backend health, or cost
updates occur in this module. The receipt supplies actual vs planned pair
and optional trusted learning reference, but upstream success alone does
not prove which result the gateway delivered (hedged attempts can both
succeed). For example, the planned pair and authorized fallback may each
report `succeeded` with distinct attempt/event IDs; both are valid attempt
receipts, and neither is a request winner until the gateway finalizes.
A future integration must require a fresh successful final receipt and
validate the current session generation/ordering before using the recorded
actual served attempt for session-affinity learning or repinning. Otherwise
leave affinity unchanged, even for a fresh successful attempt report. Do
not bill the final receipt again: usage belongs to accepted actual attempt
receipts, including failed/hedged attempts when appropriate. Expired,
replayed, conflicting or rejected reports must never update routing state.
