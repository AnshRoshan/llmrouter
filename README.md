# LLM Router

Cache-aware LLM routing: pick the **(model, backend) pair**, keep sessions
sticky when the prompt cache is economically valuable, and choose prompt-cache
TTL **per breakpoint**. Balance expected cost, estimated quality, latency and capability constraints,
rather than treating the cheapest listed model as the cheapest request.

## One decision engine, multiple gateways

LLM Router is a routing **brain**, not a replacement for an AI gateway.
Use the decision engine directly from Python or Node.js, or run it as an
HTTP sidecar alongside your gateway.

```text
                          decision request
                     +--------------------------+
                     |                          v
 Client -----> AI gateway                 LLM Router
               auth, policy,              cache economics,
               retry, execution,          quality, affinity,
               provider keys              route explanation
                     |                          |
                     |<----- recommendation ----+
                     v
                LLM provider

 Actual served route + usage + independent quality labels
     ---> gateway telemetry / evaluation ---> routing feedback
```

The gateway is the authority on access, eligible deployments, retries,
actual execution and billing. The code and integrations described below are
on the repository's main branch; published package versions may lag. The router specialises in choosing a route and
explaining it. It does not need provider credentials to make a sidecar decision.
A decision is a recommendation, not proof that a model served the request.

| Part | What it is | Install |
|---|---|---|
| [`llmrouter/`](llmrouter/) | Python package: decision, optional execution and learning layers | `pip install llmrouter[http]` |
| [`npm/llmrouter/`](npm/llmrouter/) | Node.js package: the decision engine, zero dependencies | `npm install llmrouter` |
| [`website/`](website/) | Docs and routing playground | open `website/index.html` |
| [`research/`](research/) | Research and design rationale | start at `MASTER-REPORT.md` |

Both runtimes share price cards, scoring formulas (`R*` amortization,
`E*` expiry threshold, mixed TTL policy), learned-quality checkpoints
(`llmrouter-quality-v1`) and durable-state snapshot format (`llmrouter-state-v1`).
The parity suite checks the engine's supported decision fixtures. Use an
explicit, tenant-scoped session ID for interoperable gateway sessions. The
default legacy implicit hashes remain runtime-specific; an opt-in
[canonical-v2 identity namespace](docs/canonical-identity.md) gives both
runtimes the same newly derived keys and invalidators without migrating
existing snapshots. Full cross-runtime snapshot handoff is not supported in
canonical-v2.

```bash
# Python — decisions, async execution, CLI
python -m llmrouter explain --prompt "hi" --workload chat

# Node.js — decisions, CLI
npx llmrouter explain --prompt "hi" --workload chat

# Train from supplied feedback; evaluate routing decisions in CI
python -m llmrouter train --data feedback.jsonl --out quality.json
python -m llmrouter eval --data cases.jsonl --ci --quality-model quality.json

# Gateway-agnostic decision sidecar (both runtimes; use current source)
python -m llmrouter serve --port 8787        # POST /decide
npx llmrouter serve --port 8787              # same wire format

# Supply explicit operator-configured models, backend IDs and price cards:
python -m llmrouter serve --port 8787 --fleet-config docs/fleet-config.example.json
# The example contains invented IDs/rates; replace them before real traffic.

# optional direct Python execution with local GPU + cloud
python -c "from llmrouter import Router; Router.with_ollama(openai_key='...')"
python -c "from llmrouter import Router; Router.with_deepseek(deepseek_key='...')"
```

The optional Python execution layer supports streaming (`router.astream`;
failover before the first token) and persistence of session, hit-rate,
backend-health and pair-economics state with
`Router.with_defaults(state_store=FileStateStore("state.json"))`.

## Gateway integrations

The existing `POST /decide` endpoint is the standalone integration surface.
It also accepts batched requests and exposes `/healthz`, `/stats`, `/metrics`
and `/ui`. Run it on loopback or behind authenticated, private transport.
Use [operator-owned fleet configuration](docs/fleet-config.md) and exact
gateway deployment mappings; a bundled model price class is **not**
necessarily an actual provider model ID. Both runtimes support the explicit
`constraints.allowed_pairs` allowlist, intersected with other constraints.
An empty pair list denies all routes. Integrations can negotiate and verify
`allowed_pairs_v1` on the decision response, but must still independently
enforce gateway policy. See the [wire contract](docs/sidecar-wire-contract.md).

The [gateway integration epic](https://github.com/AnshRoshan/llmrouter/issues/1)
tracks tested adapters and interoperability work. Adapters are optional; the
three in this repository are deliberately scoped integrations, not general gateway
replacements.

| Gateway | Integration status |
|---|---|
| [Bifrost](integrations/bifrost/) | Pinned Go plugin. ABI-matched full HTTP host compiled and passed twice on hosted CI; native authorization, exact-pair routing, streaming and gateway-managed fallback verified against local mock providers. No production deployment or final-delivery receipt claim. |
| [LiteLLM](integrations/litellm/) | Pinned async SDK routing integration; authenticated sidecar and loopback HTTP/SSE smoke tests, strict eligible deployments. Explicit nonstream v2 delivery receipts in a dedicated trusted no-redirect host; logical-deployment rather than physical-route proof. Generic Proxy YAML and non-text routes are not claimed. |
| [Agentgateway](integrations/agentgateway/) | Configuration-only native HTTP callout, tested with pinned real gateway binary, authenticated sidecar and loopback providers. Static isolated eligibility pool; not generic dynamic multi-tenant policy. |
| [Envoy / Agent Router](https://www.envoyproxy.io/) | External-processing bridge evaluated; deferred pending verified pre-route/auth ordering. |
| [Kong](https://developer.konghq.com/ai-gateway/architecture/) | Candidate policy/plugin extensions; deferred pending supported phase and entitlement verification. |
| [Apache APISIX](https://apisix.incubator.apache.org/ai-gateway/) | Candidate custom plugin seam; deferred until authoritative pre-balancer routing can be verified. |

Adapters should be opt-in and bounded by a timeout. They must revalidate
the recommended exact deployment against the gateway's authenticated
eligibility constraints and never bypass policy on timeout or failure.
Provider keys and raw provider errors do not belong in the sidecar.

## Evaluation and the feedback loop

The local `eval --ci` suite measures routing contract regressions; it does not
prove real-world answer quality or provider savings. For product-level claims,
record **actual** gateway outcomes and join them with independent quality labels:

- cost per successful multi-turn task, at a comparable quality floor;
- prompt cache read/write tokens and charges (separate from response-cache hits);
- latency (including p95 first-token time), throughput, errors and fallback rate;
- actual model and backend per attempt, with correlation to the recommendation.

Use the [offline gateway-observation scorecard](llmrouter/eval/gateway/) to compare
matched workloads with both native default and strongest appropriate native
affinity/routing settings, keeping fleet, eligibility and retry policy fixed.
Distinguish actual provider observations from synthetic examples; request-level
success is not externally judged task/session success.

The v1 `observed_usage` next-request feedback remains a legacy, sequential
mechanism. The private authenticated, opt-in v2 prototype exposes
`/decide/v2`, `/feedback/v2` and `/feedback/v2/final` for bounded,
process-local attempt attribution, authoritative final-served receipts and
replay detection. Finalization must reference a known successful attempt;
upstream success alone is not evidence of the response actually served.
Those stateless v2 endpoints do not apply affinity or quality learning. The
separate experimental [private authoritative affinity-v2 mode](docs/authoritative-affinity-http.md)
uses explicit host-attested final delivery to bootstrap or update a private
process-local session and consume measured affinity on the next plan. It is
loopback-only, opt-in, and not a durable gateway or a provider-savings claim.
See the [wire contract](docs/sidecar-wire-contract.md) and
[outcome-ledger design](GATEWAY-OUTCOMES.md), including capacity sizing and
restart limits. Most adapter paths use the v1 decision endpoint. The pinned
LiteLLM SDK now has an explicit opt-in, nonstream [v2 host receipt path](integrations/litellm/README.md),
with a host-confirmed delivery boundary and stable receipt replay without
repeating model execution. It does not automatically learn affinity in this
mode. Never infer a request winner from a model recommendation, an HTTP
status or the last successful provider attempt; Bifrost's pre-write hooks
and Agentgateway's access logs are not universal final-delivery proof.

The research corpus discusses why prompt-cache economics, learned quality and
session affinity may improve routing. Competitor results are not measurements
of this project, and no universal savings or superiority is guaranteed. The
bundled price cards are estimates; validate list/off-peak prices and cache
semantics against the provider and actual invoices. Routing quotes include
estimated ordinary input as well as eligible cache-prefix charges. The
migration payback model now weights recommended cache-write tiers and
configured pair-level rate factors using an estimated request horizon. It is
still a prefix-only model; provider cache layout, realized TTL and complete
whole-task cost are not inferred. Session horizon advances on explicit
logical-turn records, not repeated previews or prior usage reports.
The [gateway-native routing observability guide](docs/gateway-routing-observability.md)
explains how to distinguish modeled priced coverage from actual bills.

## Installation and release checks

The [no-publish release validation workflow](.github/workflows/release-validation.yml)
checks the built wheel and npm tarball from outside the checkout on the
minimum supported Python/Node versions and current consumer runtimes. It
reports the two independently versioned artifacts and source commit, installs
with no registry credentials, and exercises the actual CLIs and authenticated
local v2 receipt flow. It does not create a tag or publish to a registry.

## Open source: contribute and shape the roadmap

We welcome contributions to the independent routing core and optional integrations.
Start with [good first issues](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) or [help wanted](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22).
Read the [contributing guide](CONTRIBUTING.md), [community code of conduct](CODE_OF_CONDUCT.md),
and [security reporting policy](SECURITY.md).

The [roadmap](ROADMAP.md) follows three modular stages: independent **router**,
optional **gateway** layer through reuse and integrations, and optional **AI/API
management** control plane. Later stages are open design proposals, not shipped
capabilities or promised release dates.

Licensed under [Apache 2.0](LICENSE).
