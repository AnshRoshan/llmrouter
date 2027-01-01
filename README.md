<div align="center">

<a href="https://anshroshan.github.io/llmrouter/"><img src="docs/assets/readme/prism-mark.svg" width="58" height="58" alt="LLM Router prism mark"></a>

# LLMPrism (LLM Router)

**Find the right route.**

A cache-aware model and backend decision engine for the gateway you already use.

**[Website](https://anshroshan.github.io/llmrouter/) · [Try the playground](https://anshroshan.github.io/llmrouter/#demo) · [Quick start](#quick-start) · [Gateway integrations](#gateway-integrations)**

[![Test status](https://github.com/AnshRoshan/llmrouter/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/AnshRoshan/llmrouter/actions/workflows/test.yml)
[![Gateway observation eval](https://github.com/AnshRoshan/llmrouter/actions/workflows/gateway-eval.yml/badge.svg?branch=main)](https://github.com/AnshRoshan/llmrouter/actions/workflows/gateway-eval.yml)
[![License: Apache 2.0](website/assets/brand/license.svg)](LICENSE)

<a href="https://anshroshan.github.io/llmrouter/"><img src="docs/assets/readme/routing-optics.png" width="600" alt="Original LLM Router website illustration: one white gateway request refracts into a continuous symbolic color fan. A glass Decision selector passes one fading mint route toward the Sonnet example pair; dotted candidate guides are inactive. No provider calls."></a>

<sub>One request · Compare eligible routes · Select one model and backend</sub>

**Python 3.10+ · Node.js 20+ · Private HTTP sidecar**

**[How a decision works](#how-a-decision-works) · [Evidence](#what-counts-as-evidence) · [Roadmap](#roadmap)**

**[Own a major feature](ROADMAP.md#own-a-major-feature) · [Help wanted](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22) · [Contribute](#contribute)**

</div>

---

## About

LLM Router chooses a **model and backend together**. On the next turn, it weighs the value of a warm prompt cache against the cost of switching. For eligible prompt segments it recommends a cache lifetime (TTL), then explains the choice. Your gateway still decides who can send the request and where it may actually run.

Use the decision engine in **Python**, **Node.js**, or as a **private HTTP sidecar**. The default decision-only path needs no provider keys and makes no model call.

| <img src="docs/assets/readme/cache.svg" width="25" height="25" alt=""> **Keep warm context** | <img src="docs/assets/readme/pair.svg" width="25" height="25" alt=""> **Choose the exact pair** |
|---|---|
| Compare cache-affinity value against switching cost, and recommend TTL only for eligible supported prompt segments.<br>[Decision model →](#how-a-decision-works) | Filter the gateway's allowed pairs, score estimated cost, latency, quality and cache affinity, and explain the recommendation.<br>[Decision model →](#how-a-decision-works) |
| <img src="docs/assets/readme/gateway.svg" width="25" height="25" alt=""> **Use your existing gateway** | <img src="docs/assets/readme/evidence.svg" width="25" height="25" alt=""> **Measure actual outcomes** |
| Run in-process or as a private sidecar. Your gateway owns authorization, credentials, retries, hard budgets and execution.<br>[Verified adapters →](#gateway-integrations) | Evaluate observed attempts and final delivery separately from estimates. Synthetic fixtures are not proof of production savings or quality.<br>[Evaluation boundaries →](#what-counts-as-evidence) |

---

## Quick start

Published packages (Dec 29, 2026): [Python 0.6.0 on PyPI](https://pypi.org/project/llmprism/0.6.0/) and [Node.js 0.3.0 on npm](https://www.npmjs.com/package/llmprism/v/0.3.0). Python imports and the existing CLI remain `llmrouter`; Node.js imports use `llmprism`. The GitHub repository and website paths are unchanged.

The current source includes later routing fixes and opt-in SDK APIs, such as the [trusted latency preview](docs/trusted-latency-snapshot.md). The playground uses the source-derived decision engine. Do not assume those changes are in the published packages; use the source installation below for newer functionality.

**Install the published package** (choose either runtime):

```bash
# Python 3.10+ (in an activated virtual environment)
python -m pip install llmprism
python -m llmrouter explain --prompt "Refactor this function" --workload code
```

```bash
# Node.js 20+ (in your project directory)
npm install llmprism
npm exec -- llmrouter explain --prompt "Refactor this function" --workload code
```

Both examples run decision-only against the bundled example fleet, without provider keys.

**Install from source** to work on the repository or reproduce examples against the current checkout:

```bash
git clone https://github.com/AnshRoshan/llmrouter.git
cd llmrouter
```

**Python 3.10+** · From the repository root, create a virtual environment. Activate it with `source .venv/bin/activate` on macOS/Linux or `.\.venv\Scripts\Activate.ps1` in PowerShell.

```bash
python -m venv .venv
# Activate .venv for your shell before continuing.
python -m pip install -e ./llmrouter
python -m llmrouter explain --prompt "Refactor this function" --workload code
```

**Node.js 20+** · From the same repository root:

```bash
cd npm/llmrouter
npm ci --no-audit --no-fund
npm run build
node dist/cli.js explain --prompt "Refactor this function" --workload code
```

Look for `model=… backend=…` on the first line. Below it are the candidate scores, estimated cost, latency and cache assumptions. These are **routing estimates**, not responses, invoices or benchmark results. For a no-install first look, the [browser playground](https://anshroshan.github.io/llmrouter/#demo) runs the decision engine locally.

## How a decision works

1. **Filter the fleet.** Start with the gateway's allowed model/backend pairs, then enforce routing constraints such as capabilities, context and residency. The gateway must independently enforce authorization and hard budgets.
2. **Score the eligible pairs.** Compare estimated quality, cost, latency and cache affinity. The cheapest listed model may not be the cheapest next turn if switching loses a paid-for prefix.
3. **Return a plan.** Name the pair, recommend TTLs where supported and show the alternatives. The gateway executes the request, owns credentials and retries, and records which deployment actually served it.

| If you need… | Start here |
|---|---|
| An in-process engine or optional Python execution, streaming and local state | [Python package](llmrouter/) |
| A zero-runtime-dependency JavaScript/TypeScript decision engine | [Node.js package](npm/llmrouter/) |
| A shared decision service alongside your gateway | [Sidecar wire contract](docs/sidecar-wire-contract.md) · [Operator fleet configuration](docs/fleet-config.md) |
| The reasoning behind affinity, migration payback and cache expiry | [Research report](research/MASTER-REPORT.md) · [Routing observability](docs/gateway-routing-observability.md) |

### Run the sidecar

After the Python **source** quick start, run this from the repository root:

```bash
python -m llmrouter serve --port 8787 --fleet-config docs/fleet-config.example.json
```

Send a decision request to `POST /decide`. The [wire contract](docs/sidecar-wire-contract.md) documents request/response fields, batching, health and metrics. The [example fleet](docs/fleet-config.example.json) uses invented deployment IDs and prices; supply your own exact mappings before real traffic. Keep the service on loopback or authenticated private transport. An empty `constraints.allowed_pairs` denies all routes; a recommendation never grants access.

## Gateway integrations

These adapters have deliberately different scopes. A pinned host and loopback provider tests verify the stated integration, not every gateway mode or production deployment.

| Gateway | Verified surface | Important limit |
|---|---|---|
| [Bifrost](integrations/bifrost/) | Go plugin in the ABI-matched HTTP host; exact authorized pairs, streaming and gateway-managed fallback | Pre-write hooks do not prove final downstream delivery. |
| [LiteLLM](integrations/litellm/) | Pinned async SDK host; eligible logical deployments, HTTP/SSE tests, and separate opt-in, nonstream delivery-receipt and private affinity modes | Not generic Proxy YAML. The receipt identifies a logical deployment, not a physical endpoint or region. |
| [Agentgateway](integrations/agentgateway/) | Native HTTP callout in the pinned gateway binary, with an authenticated sidecar and local providers | Requires an isolated static eligibility pool; not dynamic multi-tenant policy. |

[Envoy/Agent Router](https://github.com/AnshRoshan/llmrouter/issues/85) and [Kong/Apache APISIX](https://github.com/AnshRoshan/llmrouter/issues/86) are **design proposals**, not supported adapters. All integrations must recheck the exact deployment, bound sidecar waits and preserve gateway policy on failure.

## What counts as evidence?

A recommendation, an HTTP 200 and a successfully served response are three different things. For an evaluation, join actual gateway attempts and final delivery with observed usage, latency and independent task-quality labels. Use the [offline scorecard](llmrouter/eval/gateway/) to compare matched workloads against native defaults **and** tuned native routing at a comparable quality floor. Keep the fleet, eligibility and retry policy fixed.

For a keyless first trial, [replay a five-turn quota reset](llmrouter/eval/trials/). Compare returning to the preferred route with staying on the fallback under three declared tariffs. Results are simulated fixture units, not provider bills. For multi-turn observations, [audit whole-task evidence](llmrouter/eval/gateway/task-evidence.md) using independently labeled outcomes. The [synthetic cache-evidence diagnostic](llmrouter/eval/trials/cache-evidence.md) distinguishes fresh declarations, estimates, and missing or expired evidence; it does not change routing.

The [offline quality-score diagnostic](llmrouter/eval/quality/) compares the existing portable-v2 deployed score against explicit priors and independently adjudicated held-out binary outcomes. It reports reliability and group coverage without changing selection or claiming calibrated probabilities.

The [routing microbenchmark](llmrouter/eval/routing/) times the decision itself on synthetic fleets of 2 to 100 pairs, in Python and in Node. It calls no provider and says nothing about provider speed.

Local `eval --ci` checks routing regressions; synthetic fixtures do not demonstrate production savings or answer quality. Price cards and migration payback estimates are not provider bills, and the cache-prefix model does not predict a complete task's realized cost.

<details>
<summary><strong>Feedback, identity and persistence boundaries</strong></summary>

- **Legacy v1:** `observed_usage` is sequential next-request feedback. Do not treat the recommendation as a record of actual execution.
- **Stateless v2:** the private opt-in attempt/final ledger correlates successful attempts with host-confirmed delivery and detects replay. It does not learn affinity or quality. See the [outcome ledger](GATEWAY-OUTCOMES.md).
- **Authoritative affinity v2:** a separate, experimental [loopback-only mode](docs/authoritative-affinity-http.md) can use explicit final delivery and measured cache observations on the next plan. It is process-local, not durable or distributed. The [dedicated LiteLLM SDK path](integrations/litellm/README.md) verifies a trusted, nonstream host with local mock providers.
- **Across runtimes:** Python and Node share scoring formulas and versioned checkpoint/snapshot formats, with parity tests on supported fixtures. Legacy learned-quality v1 feature semantics are runtime-local; retrain explicitly for [portable quality features](docs/portable-quality.md). Use explicit tenant-scoped session IDs. Legacy implicit hashes differ; opt-in [canonical-v2 identity](docs/canonical-identity.md) does not migrate old state or support a full cross-runtime snapshot handoff.

</details>

## Roadmap

**[Own a major feature →](ROADMAP.md#own-a-major-feature)**

| Layer | Status | Focus |
|---|---|---|
| [01 · Router](ROADMAP.md#stage-1--router) | **Active** | Routing policy, cache-aware decisions, fleet intelligence and evidence. |
| [02 · Gateway integrations/distribution](ROADMAP.md#stage-2--gateway) | Design | Build on established gateways and optional self-hostable integration/distribution, not a second required gateway. |
| [03 · AI/API management](ROADMAP.md#stage-3--aiapi-management) | Design | Explore the management layer only after the decision and gateway evidence foundations are reliable. |

The [roadmap](ROADMAP.md) keeps three layers separate: **router** (active), **gateway integrations/distribution** (design), and **AI/API management** (design). The latter two are opportunities to build on existing tools, not promised features. Existing adapters remain usable without either future layer.

## Contribute

**[Own a major feature](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3Aroadmap+label%3A%22help+wanted%22)** — help build the next major capabilities, from [routing policy and fleet intelligence](ROADMAP.md#stage-1--router) to a [self-hostable gateway stack](ROADMAP.md#stage-2--gateway) and [AI API management](ROADMAP.md#stage-3--aiapi-management). The [feature roadmap](ROADMAP.md#own-a-major-feature) lists specific implementation milestones and dependencies. Experienced contributors are welcome to propose and own a workstream across multiple PRs; comment with your implementation plan before starting.

New to the project? Pick a [good first issue](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22), browse [help wanted](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22), or follow the [routing and integrations epic](https://github.com/AnshRoshan/llmrouter/issues/1). For an eligible unassigned community issue, comment exactly `/assign me` to request assignment. See [how to claim a task](CONTRIBUTING.md#claim-a-task) for eligibility and the fork-to-PR workflow. Please use the [security policy](SECURITY.md) for sensitive reports and follow the [code of conduct](CODE_OF_CONDUCT.md).

Maintainers: [open the maintainer desk](docs/MAINTAINER_PLAYBOOK.md#maintainer-desk) for the live contributor and review queues.

[Apache License 2.0](LICENSE) · [Release validation](.github/workflows/release-validation.yml) builds and tests the independently versioned Python and npm artifacts without publishing either.

## Product information and policies

[About, privacy, cookies/local storage, draft terms, licensing, security, accessibility and help](docs/PRODUCT-INFORMATION.md). Deployment-specific terms and operator notices must be reviewed separately. Existing software license terms are unchanged.
