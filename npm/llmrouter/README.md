# llmrouter (Node.js)

Cache-aware LLM routing for JavaScript/TypeScript. Picks the **(model, backend)
pair**, keeps sessions sticky so the prompt cache survives, and chooses
prompt-cache TTL **per breakpoint**. **Zero runtime dependencies.**

This is the decision engine of the Python
[`llmrouter`](../../llmrouter) package, ported 1:1: same price cards, same
formulas (`R*` amortization, `E*` expiry threshold, TTL policy), same scoring.
The two runtimes make the **same decision** for the same request — including
when a **learned quality checkpoint** (`llmrouter train` on the Python side)
is loaded: `QualityModel.fromJson(...)` consumes it here and the parity suite
asserts identical output. State snapshots (`llmrouter-state-v1`) are also
cross-runtime: `loadSnapshotFile` / `saveSnapshotFile` restore sessions, hit
rates and circuit health from either language. `npx llmrouter serve` runs the
same HTTP decide-sidecar as Python (`POST /decide`).

```bash
npm install llmrouter
```

## Quick start

```js
import {
  Message, RoutingRequest, WorkloadClass, PolicyEngine, PriceRegistry, BackendRegistry,
} from "llmrouter";

const engine = new PolicyEngine(new PriceRegistry(), new BackendRegistry());

const decision = engine.decide(new RoutingRequest(
  [new Message("user", "refactor this function")],
  WorkloadClass.Code,
  "user-42",                                  // session id — keeps the cache warm
));

decision.modelId;      // "gpt-frontier-class"
decision.backendId;    // "openai"
decision.ttlBySegment; // Map { "system" => "1h", "history" => "5m" }
console.log(decision.explain());   // the full auditable decision
```

No network, no keys — this is the pure decision layer. Drive your own HTTP
client from the decision, or use the Python package for the full
execute/failover/learn loop.

## What it computes

- **(model, backend) pair scoring** with quality, cost, latency, a
  `switch_cost` term (the cache you throw away by leaving) and an
  `affinity_bonus` (the measured hit rate of staying).
- **Session stickiness** via rendezvous hashing with a no-oscillation lock:
  a migration must pay back in `R* = (c'·w' − c·r) / ((c − c')·r)` turns.
- **TTL per prompt segment**: system/tools/retrieved at 1h, conversation
  history at 5m — the highest-value cache lever almost nobody ships.
- **Rule F**: tool-schema or image drift inside a session scores every
  candidate cold, because it invalidates the provider's cache key.
- **Hard constraints**: quality floor, context window (pre-call), residency
  (fail closed), budget cap + closed-loop budget pacing.
- **Workload-class inference** in two entry paths: declared (free) or inferred
  via structural rules → prompt fingerprint → classifier hook → default.
- **A circuit breaker** per backend with canary-gated half-open recovery.

## CLI

```bash
npx llmrouter explain --prompt "hi" --workload chat
npx llmrouter eval --data cases.jsonl --ci --quality-floor 0.75
npx llmrouter calibrate --data cases.jsonl --target-strong-pct 0.5
```

`eval --ci` exits non-zero when quality drops below the floor, cases become
unroutable, any case assertion fails (`expected_model`, `expected_workload`,
`expected_tier`, session stickiness, perturbation pairs), or decision p50
exceeds 10 ms — the pre-merge gate for routing changes. `--baseline
report.json` adds the drift gate: the metrics may not regress against a
committed report (`--write-baseline` accepts an intentional change). The TS
harness is the numeric mirror of Python's `evaluate_cases` — the committed
suite in [`../../llmrouter/eval/v0/`](../../llmrouter/eval/v0/README.md) is
parity-checked across both runtimes, metric report included.

`npx llmrouter serve --trace trace.jsonl` appends every decision/usage event
to the same JSONL flight-recorder format the Python sidecar writes
(`llmrouter-trace-v1`) — with the same rotation + gzip history
(`--trace-max-mb`, `--trace-files`), sampling (`--trace-sample N`) and
redaction (`--trace-redact`), so one inspector reads traces from either
runtime. The sidecar also serves **`GET /ui`** (live HTML dashboard, 5s
refresh, zero JS) and **`GET /metrics`** (Prometheus text exposition), and an
optional top-level `"request_id"` on `POST /decide` is echoed into the trace
and back as an `X-Request-Id` header.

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
package today. The decision engines are kept numerically identical by paired
test suites.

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
