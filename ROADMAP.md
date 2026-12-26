# Roadmap

Our mission is to help applications choose reliable, economically sensible LLM routes across gateways and providers. The project is modular: the core should remain useful on its own, even if optional layers grow.

| Stage | Scope | Status |
|---|---|---|
| **1 — Router** | Cache-aware model/backend/TTL decisions, session affinity, feedback, evaluation, Python/Node parity, gateway adapters | Active: [core epic #1](https://github.com/AnshRoshan/llmrouter/issues/1) |
| **2 — Gateway** | Optional reference distribution and integrations with proven gateway data planes; policy, retries, provider execution and telemetry remain gateway-owned | Design/exploration: [RFC #81](https://github.com/AnshRoshan/llmrouter/issues/81) |
| **3 — AI/API management** | Separate optional control plane for model catalogues, tenancy, governance, audit, budget policies and analytics over gateway data | Design/exploration: [RFC #82](https://github.com/AnshRoshan/llmrouter/issues/82) |

Stages 2 and 3 are directions for community design, not delivery commitments. Reuse well-maintained components rather than rebuild mature gateways or API management systems. Before expanding, require a clear user need, documented interfaces, security boundaries, compatibility, realistic maintenance costs, and reproducible tests. Independent gateway/quality observations, not internal estimates alone, are needed for real-world economics.

## Own a major feature

**[Browse all major feature issues](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3Aroadmap+label%3A%22help+wanted%22).**
These are open implementation proposals, not a list of shipped capabilities.
Each issue defines a user outcome, milestones and offline acceptance tests.
Propose the first useful vertical slice in the issue, then develop it through
focused, independently reviewed PRs. Coordinate design-sensitive contracts
before coding.

### Stage 1 — Router

Keep the Python/Node routing engine independently useful: it recommends
eligible deployments, but never grants execution authority.

| Feature | Implementation milestones |
| --- | --- |
| [Capability-aware planning and SLO profiles (#120)](https://github.com/AnshRoshan/llmrouter/issues/120) | Request/capability contract; compatible pair filtering, explicit estimated SLO behavior and parity. |
| [Durable routing state and outcome ledger (#121)](https://github.com/AnshRoshan/llmrouter/issues/121) | Versioned store contract, recoverable state, duplicate-safe receipts and multi-replica tests. |
| [Fleet health and verified cache locality (#122)](https://github.com/AnshRoshan/llmrouter/issues/122) | Trusted, freshness-bound gateway signals; read-only scorer and cache-evidence tests. |
| [Routing policy trial lab (#123)](https://github.com/AnshRoshan/llmrouter/issues/123) | Deterministic multi-turn replay, matched policy arms, task-level cost and quality evidence. |
| [Calibrated quality routing (#124)](https://github.com/AnshRoshan/llmrouter/issues/124) | Offline calibration, coverage and uncertainty; compatible optional checkpoint and conservative scoring. |
| [Deployment tariff catalog and compiler (#125)](https://github.com/AnshRoshan/llmrouter/issues/125) | Versioned exact-pair rates, offline catalog import/diff and consistent route economics. |

### Stage 2 — Gateway

Compose the router with verified existing gateway data planes. Native
gateways remain responsible for credentials, authorization, execution,
limits, retries and actual delivery.

| Feature | Implementation milestones |
| --- | --- |
| [Self-hostable Docker/Helm distribution (#126)](https://github.com/AnshRoshan/llmrouter/issues/126) | Pinned gateway and router artifacts, reproducible local stack and loopback smoke tests. |
| [Native LiteLLM Proxy support (#127)](https://github.com/AnshRoshan/llmrouter/issues/127) | Verify the authorized routing seam; implement policy-preserving virtual model integration. |
| [Shadow routing and session-stable canaries (#128)](https://github.com/AnshRoshan/llmrouter/issues/128) | Side-effect-free previews, safe rollout cohorts, comparison and rollback. |
| [Gateway-native AI API policies (#129)](https://github.com/AnshRoshan/llmrouter/issues/129) | Declarative policy profiles, native identity/allowlist/quota/rate-limit mapping and enforcement tests. |
| [SDK/API and multimodal interoperability (#135)](https://github.com/AnshRoshan/llmrouter/issues/135) | Pinned native API contracts, verified client examples and tools/streaming/multimodal compatibility. |

### Stage 3 — AI/API management

Build optional management capabilities over verified gateway deployments;
the router and gateway must remain usable without this layer.

| Feature | Implementation milestones |
| --- | --- |
| [OpenTelemetry/Grafana incident console (#130)](https://github.com/AnshRoshan/llmrouter/issues/130) | Scoped route and attempt observation envelope, pinned exporter and diagnostic dashboard. |
| [Team usage reconciliation and budgets (#131)](https://github.com/AnshRoshan/llmrouter/issues/131) | Provenance-aware usage ledger, cost coverage and native gateway budget-policy handoff. |
| [GitOps control plane and verified rollout (#132)](https://github.com/AnshRoshan/llmrouter/issues/132) | Versioned scoped configuration, preflight checks, reviewed rollout and rollback. |
| [AI API catalog and developer onboarding (#133)](https://github.com/AnshRoshan/llmrouter/issues/133) | API product/version contracts, developer discovery and onboarding through verified native endpoints. |
| [Management identity, scoped RBAC and approval workflows (#136)](https://github.com/AnshRoshan/llmrouter/issues/136) | Trusted identity integration, scoped server-side roles, separation of duties and auditable policy approvals. |

### Suggested implementation order

1. **Flagship foundations:** the catalog ([#125](https://github.com/AnshRoshan/llmrouter/issues/125)), trial
   lab ([#123](https://github.com/AnshRoshan/llmrouter/issues/123)) and reference distribution
   ([#126](https://github.com/AnshRoshan/llmrouter/issues/126)). The first distribution can use existing,
   stable router contracts and a single replica.
2. **Improve and integrate:** extend capability profiles, live fleet signals
   and durable state; build native gateway policy, Proxy and rollout features
   once their authorization seams are verified. SDK/API compatibility (#135)
   builds on capability profiles (#120) and the reference distribution (#126).
   Coordinate state identity
   with [#8](https://github.com/AnshRoshan/llmrouter/issues/8), quality calibration with
   [#107](https://github.com/AnshRoshan/llmrouter/issues/107) and [#113](https://github.com/AnshRoshan/llmrouter/issues/113),
   and shadow evaluation with #123. Multi-replica reference deployments depend
   on #121.
3. **Management on a verified data plane:** build incident observability and
   usage reconciliation on supported gateway telemetry, then control-plane
   rollout and API onboarding on versioned catalog and native policy
   contracts. Establish scoped management identity and approvals (#136)
   before exposing multi-user configuration or product grant changes. Coordinate
   #136 with native policies (#129), GitOps rollout (#132) and onboarding (#133).

These priorities are guidance, not release commitments. Separate workstreams
can proceed concurrently after their prerequisites and interfaces are agreed.

## Contribution lanes

Maintainers prioritize core decision correctness, authorization, privacy, cross-runtime behavior, test/release verification and reviewed security remediation. Community contributors can own major feature workstreams as well as bounded bug fixes, docs, interoperability experiments, reproducible offline evaluations and RFCs.

| Label | Meaning |
|---|---|
| `roadmap` + `help wanted` | Major community feature workstream or design proposal |
| `good first issue` | Bounded newcomer-friendly task with acceptance criteria |
| `help wanted` / `priority: community` | Open for contributor ownership |
| `priority: critical` / `priority: maintainer` | Maintainer-prioritized correctness, architecture or safety |
| `stage: router`, `stage: gateway`, `stage: management` | Product layer |
| `area: …`, `difficulty: …` | Domain and expected complexity |
| `status: needs design` | Research/RFC and review needed before coding |

[Major feature backlog](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3Aroadmap+label%3A%22help+wanted%22) · [Browse open issues](https://github.com/AnshRoshan/llmrouter/issues) · [Newcomer tasks](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22) · [Help wanted](https://github.com/AnshRoshan/llmrouter/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22) · [Contributing guide](CONTRIBUTING.md)

## Evidence before claims

The existing gateway integrations have specifically tested scopes; they are not universal gateway replacements. See [README](README.md), the [wire contract](docs/sidecar-wire-contract.md) and [outcome-ledger design](GATEWAY-OUTCOMES.md). Synthetic reports and loopback providers support regression testing, not guaranteed production cost or quality improvements. No release date or platform completeness is promised by an open issue.
