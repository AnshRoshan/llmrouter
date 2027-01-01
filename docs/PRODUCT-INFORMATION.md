# LLM Router — product information and draft policy

Development and operational reference. This describes the reviewed product and deployment boundaries; it is not a finalized legal notice/service contract, compliance certification or change to existing software licensing.

## About

LLM Router is a cache-aware model/backend decision engine designed for in-process Python/Node or private HTTP sidecars. It recommends a route using gateway-supplied constraints; the gateway owns execution, authorization, hard budgets and credentials. Estimates are not measured model results or invoices.

## Privacy and data

Decision-only examples need no provider key and make no model call. Requests can include prompt/context descriptors and identity/route information; optional execution and integrations follow the selected gateway/provider configuration. Trace inspection and approved routing-observation projections can include opaque request identifiers, model/backend IDs, counters, latency, costs and cache/identity metadata, which may still be sensitive. A hash or truncated identifier is not anonymization of guessable input. Avoid raw prompts, responses, credentials, provider URLs containing keys and customer data in traces or examples. Each gateway operator must inventory actual data flow, retention, external providers and intended purposes.

## Cookies and local storage

The CLI/library and private sidecar do not establish a consumer login-cookie service. The browser playground runs decision examples locally; hosting and browser settings can keep their own routine records. Optional decision state/cache/trace stores are deployment-specific and not covered by a blanket retention guarantee. Clear or rotate them according to approved operator procedures; do not infer that deleting a trace removes other copies.

## Draft operational terms

Only route authorized requests and independently enforce gateway policy, required model capabilities, privacy/residency, budgets and fallback behavior. Do not treat an estimate, simulator or integration fixture as proof of actual production savings or quality. This guidance adds no restriction to the existing Apache-2.0 software license; gateway and provider service terms remain separate.

## Licensing and third-party notices

The root and Python/npm package licenses retain Apache License 2.0. Follow its requirements and preserve applicable notices. Provider/model services, gateway integrations, user inputs and generated results have independent rights; this documentation does not change the grant.

## Security

Keep sidecars private, authenticate and authorize at the gateway, and use deadlines, scoped configuration and non-sensitive identifiers. Review the exact host and supported adapter boundary before relying on it. Use the existing SECURITY.md for security reporting, and do not disclose exploitable details or private traces in routine public issues.

## Accessibility

Website product and policy text should be readable without running the playground. Validate keyboard navigation, focus, zoom and assistive technology for the actual website/dashboard; no formal conformance claim is made.

## Help and contact

For ordinary code defects, see the repository's issue/contribution guidance; follow SECURITY.md for vulnerability reporting. Share synthetic minimal examples rather than raw customer requests. Deployments must publish their own operator privacy/support contact and rights/retention procedure. This page is product guidance, not a hosted service contract.

## Before deployment or distribution

Confirm the actual operator/publisher and contact channels, enabled categories and purposes, retention and backup handling, data access/correction/deletion process, authorized external recipients, applicable jurisdiction and legal terms, license inventory and packaged notices, and accessibility evidence. Review applicable local rules (for example the phased [India DPDP Rules 2025](https://www.meity.gov.in/static/uploads/2025/11/53450e6e5dc0bfa85ebd78686cadad39.pdf)) only for the actual installation. See [GitHub licensing guidance](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/licensing-a-repository) and the [Open Source Definition](https://opensource.org/osd). No provider calls, release or legal compliance claim are implied.
