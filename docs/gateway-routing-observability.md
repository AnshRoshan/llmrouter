# Gateway-native routing observability

Let a gateway (e.g., Bifrost or LiteLLM) handle credentials, request execution,
retries/fallbacks, authorization, dashboards, and actual billing. Use llmrouter
as a decision engine, not as a second gateway or duplicated operator UI.

## Log the recommendation before execution

Pass a **unique opaque, non-sensitive request ID** per routing invocation (per
batch item for batch decisions). The sidecar echoes the single request ID in
`X-Request-Id` and uses it for optional decision tracing. Use the same ID in the
gateway's request context. Never use a prompt, credential, user identity, or
reusable session key as a request ID.

Do **not** forward all of `POST /decide` into gateway logs. Its existing wire
contract contains session identifiers, free-form reasons, and the full candidate
array. For a successful decision response, construct a versioned, bounded
explanation using the same helper in either runtime:

```python
from llmrouter.trace import gateway_explanation

# response.json() is the successful POST /decide response.
explanation = gateway_explanation(response.json(), request_id=request_id)
logger.info("llmrouter recommendation", extra={"routing_explanation": explanation})
```

```js
import { gatewayExplanation } from "llmrouter";

// response is the successful POST /decide Response.
const explanation = gatewayExplanation(await response.json(), requestId);
logger.info({ routing_explanation: explanation }, "llmrouter recommendation");
```

The returned `llmrouter-gateway-explanation-v1` is a JSON object:

- Selected model/backend identifiers, known workload/source, classification
  confidence, session-reuse/switch/stranded flags, and TTL **recommendation**.
- Candidate count and economics for the **exact selected pair**; at most one
  comparison, the first differently ranked model/backend pair. The comparison
  is not necessarily cheaper/better; policy may deliberately select a sticky
  pair away from the top of the candidate list.
- Score, predicted quality, estimated cost and latency, affinity (a routing
  signal), and estimated switching cost. Unknown/malformed/non-finite values
  become `null`, not invented zeroes.
- Fixed field names, at most two candidate objects, five recognized TTL
  segments and only identifier-shaped ASCII strings up to 128 characters.
  IDs must still come from approved non-sensitive configuration/context; a
  length/character check is not a general-purpose secret scanner.

No prompt/messages, session keys, sticky keys, arbitrary reasons, credentials,
or client IDs are copied from the routing request/response. The candidate list
is not logged. This helper does not change the existing `/decide` response.

For a native Bifrost Go plugin, apply the same allowlist to the sidecar response
and attach the structured explanation to the existing
[routing-engine log trail](https://docs.getbifrost.ai/plugins/writing-go-plugin)
(e.g. its `AppendRoutingEngineLog` hook) and record the participating engine.
Do not use a prompt or raw response in a log message. LiteLLM deployments can
record the same projected values in their configured gateway logging callback.
These are integration patterns, not bundled or deployed gateway plugins.

## Join actual outcomes in the gateway

Treat the selected pair as **recommended**, then log the actual model/backend
served, final status, observed provider token counts (including cache
read/write), measured latency, and actual billed cost when available. Use the
original request correlation ID; keep attempt IDs separate for retries and
fallbacks. An unsuccessful or sampled-out decision may have no trace row.
A missing observation is unknown, not zero cost or a successful cache hit.

The legacy sidecar can receive previous-turn usage in a subsequent request's
`observed_usage`. Never label that usage with the current turn's request ID.
If writing trace usage fields explicitly, `usage_fields(..., request_id=...,
backend_id=...)` / `usageFields(..., {request_id, backend_id})` carry only an
*actual known outcome's* correlation. The fields are optional; no inferred
relationship to the recommendation is created by these helpers.

When the adapter knows them, `cache_miss_tokens` and
`cache_write_1h_tokens` are optional usage trace fields. Explicit misses need
not be billable cache writes (implicit caches can miss without a write charge).
The local trace summary uses explicit misses for the hit-rate denominator,
falling back to cache writes for legacy rows that lacked a miss counter.
A 1-hour write count is a subset of writes, not additional tokens.

The local Python trace summary's `cost_usd` is the modeled subtotal of its
priced usage rows, not total gateway spend. It is `null` (displayed as
"unknown") if no rows have a valid price; a priced zero is distinct. The
`cost_coverage` object counts `usage_rows`, `priced_rows`, and
`unpriced_rows`; any unpriced row means the subtotal is incomplete. The text
and HTML reports show that coverage, and the chart only plots priced rows.
This change does not change the existing live sidecar `/stats` or
`/metrics` API; use the gateway's authoritative billing data for real cost.

The local JSONL trace and `llmrouter trace` inspector remain available for
router debugging/training. That legacy trace can contain prompt text and
free-form reasons; `--trace-redact` hashes its text field but is not a blanket
PII/secret redactor. Store it only with suitable permissions/retention and do
not export it wholesale to a gateway. The bounded explanation above is a
separate, prompt-free log projection. No additional dashboard is required.
