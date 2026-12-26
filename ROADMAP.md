# Roadmap

Our mission is to help applications choose reliable, economically sensible LLM routes across gateways and providers. The project is modular: the core should remain useful on its own, even if optional layers grow.

| Stage | Scope | Status |
|---|---|---|
| **1 — Router** | Cache-aware model/backend/TTL decisions, session affinity, feedback, evaluation, Python/Node parity, gateway adapters | Active: [core epic #1](https://github.com/AnshRoshan/llmrouter/issues/1) |
| **2 — Gateway** | Optional reference distribution and integrations with proven gateway data planes; policy, retries, provider execution and telemetry remain gateway-owned | Design/exploration: [RFC #81](https://github.com/AnshRoshan/llmrouter/issues/81) |
| **3 — AI/API management** | Separate optional control plane for model catalogues, tenancy, governance, audit, budget policies and analytics over gateway data | Design/exploration: [RFC #82](https://github.com/AnshRoshan/llmrouter/issues/82) |

Stages 2 and 3 are directions for community design, not delivery commitments. Reuse well-maintained components rather than rebuild mature gateways or API management systems. Before expanding, require a clear user need, documented interfaces, security boundaries, compatibility, realistic maintenance costs, and reproducible tests. Independent gateway/quality observations, not internal estimates alone, are needed for real-world economics.

## Contribution lanes

Maintainers prioritize core decision correctness, authorization, privacy, cross-runtime behavior, test/release verification and reviewed security remediation. Community contributors can take bounded bug fixes, docs, interoperability experiments, reproducible offline evaluations and RFCs.

| Label | Meaning |
|---|---|
| `good first issue` | Bounded newcomer-friendly task with acceptance criteria |
| `help wanted` / `priority: community` | Open for contributor ownership |
| `priority: critical` / `priority: maintainer` | Maintainer-prioritized correctness, architecture or safety |
| `stage: router`, `stage: gateway`, `stage: management` | Product layer |
| `area: …`, `difficulty: …` | Domain and expected complexity |
| `status: needs design` | Research/RFC and review needed before coding |

[Browse open issues](https://github.com/AnshRoshan/llmrouter/issues) · [Newcomer tasks](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) · [Help wanted](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22) · [Contributing guide](CONTRIBUTING.md)

## Evidence before claims

The existing gateway integrations have specifically tested scopes; they are not universal gateway replacements. See [README](README.md), the [wire contract](docs/sidecar-wire-contract.md) and [outcome-ledger design](GATEWAY-OUTCOMES.md). Synthetic reports and loopback providers support regression testing, not guaranteed production cost or quality improvements. No release date or platform completeness is promised by an open issue.
