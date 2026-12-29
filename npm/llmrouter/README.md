# LLMPrism (Node.js)

Cache-aware LLM routing for JavaScript/TypeScript. Picks the **(model, backend)
pair**, keeps sessions sticky so the prompt cache survives, and chooses
prompt-cache TTL **per breakpoint**. **Zero runtime dependencies.**

Repository links below follow current source, not a version-pinned release.

This is the decision engine of the Python package
([`llmrouter` source](https://github.com/AnshRoshan/llmrouter/tree/main/llmrouter)), using the same design, price cards,
formulas (`R*` amortization, `E*` expiry threshold, TTL policy), and scoring.
The two runtimes compare covered decisions in a parity suite, including
fixtures with a **learned quality checkpoint** trained in Python and loaded
with `QualityModel.fromJson(...)` here. Historical quality-v1 checkpoints keep
Node's original feature encoding (which can differ from Python on Unicode and
structured input). Retrain in Python with `--portable` for the explicit v2
feature contract; see [source compatibility guidance](https://github.com/AnshRoshan/llmrouter/blob/main/docs/portable-quality.md).
This is fixture-based validation, not a guarantee of identical output for
every request, state or provider.
State snapshots (`llmrouter-state-v1`) have a shared format and covered
restore fixtures; use separate state files per process, not one concurrently
written file. `npx llmprism serve` exposes the HTTP decision sidecar
(`POST /decide`); your gateway executes the recommendation and owns
credentials, rate limits, failover, and billing.

```bash
npm install llmprism
```

## Decision-only quick start

From the repository root, install and build the Node package, then run:

```bash
npm --prefix npm/llmrouter ci
npm --prefix npm/llmrouter run build
node npm/llmrouter/examples/decision-only.mjs
```

The [source example](https://github.com/AnshRoshan/llmrouter/blob/main/npm/llmrouter/examples/decision-only.mjs) prints an eligible model and backend
for each of two turns in one session. `recordDecision()` records the planning
choice locally. `reusedSession` indicates that the next decision reused that
state. Cache hits and final delivery require observations from the system that
executes the request.

If you have installed the published package, the same primitives are
available from `llmprism`:

```js
import { Message, RoutingRequest, WorkloadClass, buildEngine } from "llmprism";

// The bundled decision-only defaults register candidate backends.
const engine = buildEngine();
const request = new RoutingRequest(
  [new Message("user", "refactor this function")],
  WorkloadClass.Code,
  "opaque-session-42",
);

const decision = engine.decide(request);
engine.recordDecision(request, decision); // pin local session for next turn
console.log(decision.explain());           // recommendation, not a provider response
```

No network, no keys — this is the pure decision layer. Drive your own HTTP
client from the decision, or use the Python package for the full
execute/failover/learn loop.

## What it computes

- **(model, backend) pair scoring** with quality, cost, latency, a
  `switch_cost` term (the cache you throw away by leaving) and an
  `affinity_bonus` (a prior updated from observed cache usage when available).
- **Session stickiness** via rendezvous hashing with a no-oscillation lock:
  a migration's modeled cache-prefix cost must pay back in
  `R* = (c'·w' − c·r) / (c·r − c'·r')` following reads after the migration
  request. Use each viable pair's effective price and backend cost factor
  (ordinary input below its cache minimum); cold writes weight the same 1h/5m
  segment recommendation returned for that candidate. Count the migration
  request in the estimated inclusive horizon. Following turns assume warm
  reads at decision-time rates, not predicted future expiry, full task cost
  or an actual invoice.
- **TTL per prompt segment**: where mixed tiers are supported, longer TTL for
  stable segments and shorter TTL for history can be recommended.
- **Rule F**: tool-schema or image drift inside a session scores every
  candidate cold, because it invalidates the provider's cache key.
- **Hard constraints**: quality floor, context window (pre-call), residency
  (fail closed). Cost caps are soft: an over-budget fallback is reported;
  the gateway must enforce hard spend limits.
- **Workload-class inference** in two entry paths: declared (free) or inferred
  via structural rules → prompt fingerprint → classifier hook → default.
- **A circuit breaker** per backend with canary-gated half-open recovery.

## CLI

```bash
npx llmprism explain --prompt "hi" --workload chat
npx llmprism eval --data cases.jsonl --ci --quality-floor 0.75
npx llmprism calibrate --data cases.jsonl --target-strong-pct 0.5
```

`eval --ci` exits non-zero when estimated quality drops below the floor, cases become
unroutable, any case assertion fails (`expected_model`, `expected_workload`,
`expected_tier`, `expected_backend`, `expected_candidate_pairs`, session stickiness,
perturbation pairs), or decision p50 exceeds 10 ms — the CI fixture gate for routing
changes. `--baseline report.json` adds the drift gate: the metrics may not regress
against a committed report (`--write-baseline` accepts an intentional change). The TS
harness is the numeric mirror of Python's `evaluate_cases` — the committed suite in
[`llmrouter/eval/v0/` source](https://github.com/AnshRoshan/llmrouter/blob/main/llmrouter/eval/v0/README.md) is parity-checked across
both runtimes, metric report included.

`npx llmprism serve --trace trace.jsonl` appends recorded decision/usage events
to the same JSONL flight-recorder format the Python sidecar writes
(`llmrouter-trace-v1`) — with the same rotation + gzip history
(`--trace-max-mb`, `--trace-files`), sampling (`--trace-sample N`) and
redaction (`--trace-redact`), so one inspector reads traces from either
runtime. The sidecar also serves **`GET /ui`** (live HTML dashboard, 5s
refresh, zero JS) and **`GET /metrics`** (Prometheus text exposition), and an
optional top-level `"request_id"` on a successful single `POST /decide`
is echoed in its decision trace row (if retained after sampling) and back as
an `X-Request-Id` header. Each batch item may carry its own ID. Prior-turn
`observed_usage` belongs to that prior execution, not the current request ID.
Only report usage for a known serialized session when the prior selected
pair actually served the request; v1 feedback is not retry-idempotent.
Live `/stats.cost_estimate` is a process-local modeled subtotal with
priced/unpriced report coverage and a nullable amount. The cost metric
is intentionally absent when no usable price is known; use coverage
metrics and authoritative gateway billing rather than the legacy numeric
placeholder.

The raw trace may contain prompt text, session/client identifiers and
free-form reasons. `--trace-redact` hashes the text field only; it is not
blanket PII or secret redaction. Restrict file permissions and retention,
and do not send provider credentials to a decision sidecar.

Storage is local-only and append-only JSONL: ~1 KB per turn raw, ~120–180
bytes/event once the size-based rotation (default 32 MB) gzips closed
segments — smaller than CSV while keeping the nested event schema. See the
Python README's *Where your data lives* section for the full rationale.

## The 2026 cache-price matrix

The bundled price cards encode the cache-economics leaders: DeepSeek (cache
hits ~30× under misses, `DEEPSEEK_CACHE`), Gemini (90% off implicit cache with
a 2,048-token floor, `GEMINI_CACHE`), Kimi (~80% off, `KIMI_CACHE`), and an
`OPENAI_CACHE_WRITE` semantic for GPT-5.6-era three-bucket billing. DeepSeek's
card also carries **peak/off-peak billing** (half-price input outside 01-04 /
06-10 UTC Mon-Fri) that applies only when you stamp `at_utc` on `decide()` —
without it you get list price, never a silent discount. These cards ship
without default backends, so they become candidates only when you register
one — adding them changes no decision by itself. See
`../../research/11-market-landscape-2026.md` for the verified multipliers.

## Not in the JS port (yet)

Delegation (lead/sidekick briefs), the async execution layer (retries,
failover, adapters), and provider usage-counter parsing live in the Python
package today. Paired test suites and the parity harness check covered
decision and state fixtures; they do not verify every runtime path.

## Development

```bash
npm install
npm test        # builds, then runs the node:test suite
```

## Security posture

Zero dependencies and no eval/templates/plugin-loading. The sidecar binds
127.0.0.1 by default and *refuses* a non-loopback bind without a token
(the Bifrost CVE-2026-90898 class); auth comparison is constant-time. See
`../../research/12-security-posture.md` for the full LiteLLM-failure mapping.

## License

Apache-2.0
