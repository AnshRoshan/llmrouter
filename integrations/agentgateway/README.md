# Agentgateway native HTTP callout (configuration-only, tested prototype)

Run llmrouter as a decision sidecar behind the open-source [Agentgateway](https://agentgateway.dev/), rather than creating another provider proxy. Agentgateway owns authentication, provider credentials, transport, streaming, rate limits/budgets and gateway observability. The only interface between the two is an authenticated HTTP POST to llmrouter's existing `/decide`.

This configuration is a **dedicated, static authorized deployment pool** for simple text-chat requests. It is not a general dynamic, multi-tenant integration. It has no new service, no gRPC adapter, no custom gateway plugin, no core dependency and no outcome feedback submission.

## Pinned, verified interface

The [v1.8.1 release](https://github.com/agentgateway/agentgateway/releases/tag/v1.8.1) (commit `b22a72a024a29699b559ea8df2deb32c7bcb4ccf`) ships a Linux amd64 binary. Its [tagged callout example](https://github.com/agentgateway/agentgateway/blob/v1.8.1/examples/llm-callout-switchyard/config.yaml) demonstrates the native extension. The [virtual-model documentation](https://agentgateway.dev/docs/standalone/latest/documentation/llm/virtual-models/) defines callout body/header transformations, private model targets and failure behavior. The version-specific configuration was locally validated against and exercised through the real pinned binary, not merely compared to examples.

Acquiring the official binary is enough to run the smoke suite; no Rust/Go build or provider account needed. From the repository root on Linux amd64:

```sh
target="$(mktemp -d)/agentgateway"
curl --fail --silent --show-error --location --max-time 120 \
  https://github.com/agentgateway/agentgateway/releases/download/v1.8.1/agentgateway-linux-amd64 \
  -o "$target"
printf '%s  %s\n' '69ed119d794b772eaeab84e7384043a8557c3b336c7a1988284ad682549bb191' "$target" | sha256sum -c -
chmod +x "$target"
PYTHONDONTWRITEBYTECODE=1 python3 integrations/agentgateway/smoke.py --agentgateway "$target"
```

The Python sidecar runs from the source tree. To verify the built Node sidecar too (Node 20+), build it and name its CLI:

```sh
(cd npm/llmrouter && npm ci --ignore-scripts --no-audit --no-fund && npm run build)
PYTHONDONTWRITEBYTECODE=1 python3 integrations/agentgateway/smoke.py --agentgateway "$target" \
  --node-sidecar npm/llmrouter/dist/cli.js
```

The harness verifies the checksum, version and revision again before launching the gateway. It builds disposable configs, ephemeral loopback ports, synthetic credentials and mock upstreams. It never uses real API keys or charged provider requests. CI performs the same checks with both sidecars, in a network namespace that has only loopback. That isolates the test, and is no sandbox for untrusted code. The harness itself uses no HTTP proxy of the environment and follows no redirect, so in a run by hand its own requests stay on loopback too.

## Native routing configuration

Use [config.example.json](config.example.json), which uses two loopback-only OpenAI-compatible endpoints for the demonstration. To adapt it:

1. Start the existing sidecar with authentication enabled, e.g. `python -m llmrouter serve --host 127.0.0.1 --port 8787 --token "$LLMROUTER_TOKEN"`. Use a high-entropy token provisioned through a secret manager; note the CLI argument's process visibility. Run the gateway and sidecar inside the same trusted environment (or configure an HTTPS callout with certificate verification). Do not expose the sidecar to untrusted callers. See the router's documented strict eligibility interface.
2. Provision `AGENTGATEWAY_CLIENT_KEY`, `PROVIDER_A_KEY`, `PROVIDER_B_KEY` and `LLMROUTER_TOKEN` using your deployment's secret management. The configuration contains environment references only. The sample binds gateway/admin/metrics on loopback. Replace the mock model names and base URLs with explicitly configured real deployments corresponding to the exact router model/backend cards; update provider formats as appropriate. Two symbolic pairs map one-to-one to the two concrete internal Agentgateway aliases. Keep the mapping and exact allowlist in both callout expressions aligned; do not introduce wildcard or dynamically constructed provider URLs.
3. Restrict the gateway to a single approved team/tenant deployment pool. Only keys registered by the operator with verified `apiKey.llmrouter_pool == "dedicated"` metadata are accepted; the policy explicitly requires that metadata before the decision, and each concrete model independently requires it before execution. Use the gateway's native per-key budgets and rate limits for your deployment. The [virtual key/model access documentation](https://agentgateway.dev/docs/standalone/latest/documentation/configuration/security/authentication/virtual-keys/) and [model-level HTTP authorization](https://agentgateway.dev/docs/standalone/latest/documentation/configuration/security/authorization/http-authz/) describe why the second guard matters. A key's `allowedModels` restriction checks the client-facing virtual alias, not every possible target. It is **not** sufficient by itself to enforce target authorization. Do not give a new tenant with different eligibility access to this static pool; give them a separate namespace/configuration with its own approved maps and sidecar or design authenticated dynamic eligibility first.
4. Validate the copied config and start the gateway with the pinned binary. Send a regular OpenAI chat request with the opt-in virtual model, using the gateway virtual key rather than router or provider credentials:

```sh
agentgateway --validate-only -f config.example.json
agentgateway -f config.example.json

curl -sS http://127.0.0.1:4000/v1/chat/completions \
  -H "Authorization: Bearer $AGENTGATEWAY_CLIENT_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"llmrouter-auto","messages":[{"role":"user","content":"Hello"}]}'
```

These sample provider URLs must be backed by local endpoints or deliberately replaced. The smoke suite supplies both mocks automatically; it does not require starting anything manually.

### How the decision is constrained

- Only the reserved bare alias `llmrouter-auto` invokes the native HTTP callout. An explicitly configured public model uses the gateway's usual route and never calls llmrouter. Internal and unknown explicit model IDs are denied; there is no wildcard.
- A 1 MiB gateway frontend buffer cap and the CEL body predicate restrict the automatic route to small normalized text chat; only an explicit list of ordinary text-chat parameters is accepted. Each message has only `role` and string `content` (system/user/assistant). Tool calls, legacy functions, non-text content, extra destination/credential fields, and other API routes cannot reach the decision or provider through this alias. The original valid inference request remains in Agentgateway; only a projected message list and exact eligibility constraints are used for the decision. The gateway's native policy still governs model execution.
- The callout uses its own backend authentication policy with the router token and a 750 ms request deadline. It does not forward client Authorization, cookies, key or tenant headers. The configured gateway transformations additionally strip client-only credential/routing headers from downstream provider requests. The provider credentials remain configured on the gateway models, never from the caller or decision response.
- Strict `constraints.allowed_pairs` and `allowed_models` send the static permitted symbolic pairs. The **same successful decision response** must have the complete comma-delimited `allowed_pairs_v1` token in `X-LLMRouter-Capabilities`, and an exact known model/backend pair with no non-null error. The response CEL maps the pair to a static internal alias; an unknown pair, mismatched backend, missing/invalid proof, malformed body, non-2xx response or timeout fails closed. No health probe or cached decision can substitute for same-response proof. Deliberately leave the native callout fallback/cache settings absent: the default failure mode rejects the request. Native per-target authorization still runs and may deny dispatch. No incoming header can spoof the router response proof.
- The router consumes normalized prompt content. Use a trusted/private sidecar, disable/redact prompt-bearing traces and debug logs, and avoid exposing gateway admin endpoints. The static proof check uses the gateway's decoded JSON response; it is not a raw duplicate-key validating parser. The response is trusted only for selection within the fixed approved pair map, never for provider URLs, credentials, authorization or spending limits.
- Each request receives independent opaque random UUID session and correlation IDs, with no raw client identity/session values or prompt-derived session keys. This safe initial configuration deliberately disables cross-turn learned stickiness rather than key decisions by untrusted headers. Agentgateway's own key/region/cache policies and actual serving identity remain authoritative. For real cache-affinity measurement, add a separately reviewed authenticated namespace for a stable opaque conversation ID; do not enable a session-keyed decision cache from caller-controlled metadata. Model/provider names alone do not prove that the same provider account, API key or cache region is used. No provider TTL directives or v2 actual-outcome feedback are emitted, so predicted economics are not measured savings.

## Test coverage and limitations

The smoke harness was exercised against the **real pinned v1.8.1 binary** and current llmrouter main. It checks the actual Python sidecar and two local mocked OpenAI-compatible providers, then uses a fault-injecting local mock decision response endpoint so failures are deterministic:

- Real authenticated strict `/decide` → real gateway → actual local provider HTTP call.
- With `--node-sidecar`, the built Node CLI as a child process, healthy within 15 seconds and always stopped: authenticated `/healthz`, and an eligible pair with the `allowed_pairs_v1` proof in the same direct `/decide` response. Then a separate request through the real gateway must reach that eligible target of the deterministic fixture with exactly one provider call and the matching model and content. The two requests are not correlated as one decision or receipt.
- Both permitted symbolic pairs, independent synthetic provider credentials, exact filter and per-request UUIDs.
- Explicit public route bypass, rejection of internal/unknown models and invalid/missing/out-of-pool client keys, with zero decision/upstream calls where applicable.
- Real gateway-managed SSE streaming with mock SSE payloads.
- Missing/prefix-only or caller-spoofed proof, unknown/mismatched pair, error, malformed JSON, non-2xx **even with valid proof and pair**, and timeout: zero new provider calls.
- Unsupported tools/functions, multimodal, destination overrides, and oversized bodies: zero sidecar/provider calls.
- Native model authorization remains authoritative: deliberate model policy drift refuses a proof-bearing result without provider contact.
- Client header markers and synthetic credentials/prompts are not leaked to the wrong service or captured gateway logs in the tested default logging configuration.

This verifies the native runtime path without live model credentials. It is **not** a production multi-tenant deployment, proof of warm cache hits, provider region/key pinning, budget reservation semantics, or an integration with Kubernetes/Envoy Agent Router/other gateway releases.

### Shared text-chat golden fixture (#111; pinned native proof verified)

The optional [golden harness](golden_text_smoke.py) reuses the [shared synthetic
fixture](../fixtures/text-chat-golden-v1.json) and the existing pinned Linux
v1.8.1 binary. The static dedicated pool already uses the same two symbolic
pairs. The harness retains the existing configuration and its separate native
target authorization; it does not imply equivalence to Bifrost's A-only grant
or dynamic per-request authorization. The original default Python/Node smoke
command and limits tests remain unchanged.

The additional required CI phase checks the actual native gateway,
configured Python decision service and two loopback mocks in a separate
loopback-only network namespace. It verifies one actual callout and same-response
proof/selected exact pair, one mapped A inference POST (zero B), the four
ordered text messages, `.25` temperature, the one unambiguous 37-token cap
(regardless of the actual OpenAI-compatible cap spelling), a nonstreaming
response, and exactly one correlated decision trace with the expected first-user
redaction digest. It checks known synthetic prompt/credential markers against
raw and decoded values, permits prompts only in the original message field and
the proper credential only in its singleton authorization header, and retains
every normalized header occurrence. The valid function-tool control must receive
the exact pinned native `503 virtual_model_callout_failed` response, the
specific bounded fresh host log diagnostic (ModelRouting, the false CEL branch's
`fail()` arity error), and zero new decision/inference POSTs or trace rows. A
mismatch fails the check; arbitrary 5xx responses are not accepted as a refusal.
The existing whitelist intentionally excludes tools. At the pinned revision
[CEL `fail` expects an argument](https://github.com/agentgateway/agentgateway/blob/b22a72a024a29699b559ea8df2deb32c7bcb4ccf/crates/celx/src/general.rs#L359-L361),
and the [callout request evaluates CEL before networking](https://github.com/agentgateway/agentgateway/blob/b22a72a024a29699b559ea8df2deb32c7bcb4ccf/crates/agentgateway/src/llm/router_callout.rs#L86-L112).
The native [fail-closed error maps to HTTP 503](https://github.com/agentgateway/agentgateway/blob/b22a72a024a29699b559ea8df2deb32c7bcb4ccf/crates/agentgateway/src/llm/model_router.rs#L306-L346).
This is not ideal client 4xx validation, and this test does not normalize status
or change production CEL, authorization or native handling. No capability
inference is made from a mock response or an unrelated probe.

**Evidence status:** the [successful hosted pinned v1.8.1 CI run](https://github.com/AnshRoshan/llmrouter/actions/runs/52619303947)
verified the positive text path: native `max_tokens=37`, exactly one mapped A
inference POST and zero B. The corrected unsupported-tool control passed the
exact native 503 response and diagnostic, with zero new decision/inference POSTs
and unchanged trace bytes, rechecked after host and mock shutdown. This fixture
does not prove Node golden parity, real provider costs, cache warmth, latency, final client
delivery, or broader gateway compatibility. No new binary download, credentials,
or artifact publication is required beyond the existing verified pinned workflow.

### Why this seam first

The direct HTTP callout is substantially lighter than separate Envoy ExtProc or API-gateway custom plugin servers. Agentgateway's [native virtual models](https://agentgateway.dev/docs/standalone/latest/documentation/llm/virtual-models/) give a supported pre-provider routing hook with fail-closed behavior. Generic Envoy ExtProc can be a later integration, but route cache mutation needs deliberate authorization ordering; Kong and APISIX need additional version-specific plugin/lifecycle proofs. No provider proxy is implemented in this directory.
