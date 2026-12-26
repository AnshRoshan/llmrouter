# LiteLLM SDK integration

The gateway remains the authority; llmrouter supplies a **recommendation**, not
provider credentials, an execution gateway, or a replacement for LiteLLM's
access, budget, and deployment-health checks.

This adapter supports the dedicated, opt-in async chat model group in the
LiteLLM Python SDK. It intentionally uses the documented
[RoutingPlugin](https://docs.litellm.ai/docs/routing_plugins) candidate-narrowing
interface. It never replaces the deployment object or uses the
[whole-selection custom strategy](https://docs.litellm.ai/docs/router/learn/strategies),
because the latter can bypass ordinary selection filters. LiteLLM's
[selection pipeline](https://docs.litellm.ai/docs/router/learn/selection) remains
responsible for blocked deployments, health, and enabled pre-call checks.

## Install and exercise locally

This optional integration is not a core dependency. From the checkout root,
in a dedicated Python virtual environment:

```sh
pip install -e llmrouter -r integrations/litellm/requirements.txt
python -B -m unittest discover -s integrations/litellm/tests -v
```

The bridge checks for the explicitly tested LiteLLM release, **1.115.1**.
Do not deploy an untested version of this routing/filter contract. Review
LiteLLM's current security advisories and release integrity, and re-run the
real SDK smoke tests before upgrading. Testing uses synthetic inputs, mocked
sidecar responses, one actual loopback HTTP sidecar, and LiteLLM's mocked providers, not paid model calls.
The dedicated integration workflow runs these tests on relevant pull requests
and main-branch pushes with a read-only token and no provider credentials.
A live negotiated exact-pair smoke test runs when the core sidecar supports
`allowed_pairs_v1`; on earlier cores it is explicitly skipped.

### Local end-to-end provider HTTP smoke

With a core version that supports `--fleet-config` and `allowed_pairs_v1`, run:

```sh
python -B -m unittest discover -s integrations/litellm/tests -p test_loopback_gateway.py -v
```

This starts the real Python CLI sidecar in a subprocess with an explicit
[invented fleet](tests/fixtures/local-fleet.json) and three loopback
OpenAI-compatible provider HTTP servers. Unlike tests using LiteLLM's
`mock_response`, the SDK makes real (local-only) provider requests, including
SSE streaming. The test asserts the actual provider model/backend per request,
opaque same-session and cross-tenant trace keys, and that the cheaper denied
backend never receives a call. It injects a 503 into the primary endpoint to
verify no implicit cross-provider fallback, then makes a fresh, explicitly
alternate-authorized host call. The sidecar trace records the recommendation,
not proof of actual upstream execution: the separate HTTP call records prove
which fixture endpoint received it.

The fixture's token counters use word counts and a toy backend-local cache
for repeated exact system prefixes. These are **synthetic fixture values**,
not model tokenizer measurements, actual provider cache hits, real costs,
or measured model quality. No paid API credentials or requests are used.
All listeners bind to IPv4 loopback and are stopped on test completion; the
same path-filtered SDK CI also runs this test. This does not test LiteLLM Proxy
YAML, a full deployed gateway, external providers, production load or actual
quality/cost gains.

Run the llmrouter sidecar separately (loopback is the default). Keep the
sidecar private, turn **off** prompt-bearing traces, and use an authenticated
TLS endpoint if deployed on another host. See the main package's documentation
for sidecar operation.

## Setup in an authenticated SDK application

Use an operator-owned, one-to-one mapping from llmrouter's (model, backend)
pair to LiteLLM's provider model string. Each deployment belongs to just the
virtual model group; repeated provider/model strings, which could hide multiple
deployments with different endpoints or credentials, are rejected. Supply each
deployment's unique, stable, explicit `model_info.id`. It must not be derived
from rotating credentials or a mutable endpoint, so native deployment identity
and associated health/accounting keys can remain stable through credential
rotation. This plugin narrows provider/model strings (the documented LiteLLM
hook), not arbitrary deployment IDs: keep exactly one configured deployment
per explicit provider/model string (case-ambiguous aliases are rejected) and
rebuild the bridge when changing the fleet. A changed physical deployment needs
a new deployment ID; preserve the ID only when rotating credentials for the
same deployment. The virtual group must be a bare name. No wildcard,
auto-router, or arbitrary request-supplied destination is allowed.

The bundled sidecar uses representative model classes, not live provider model
aliases. The following is an illustrative mapping; set the actual deployed
provider models and verify their price/capability cards in the sidecar match
your fleet. Do not assume the default representative prices are actual rates.

```python
# Run from the checkout root, or arrange this directory on your application path.
import os
import sys

sys.path.insert(0, "integrations/litellm")
from bridge import AuthorizationScope, LiteLLMBridge, Route, SidecarClient

virtual = "llmrouter-auto"
routes = [
    Route("gpt-mini-class", "openai", os.environ["LITELLM_OPENAI_MODEL"]),
    Route("claude-sonnet-class", "anthropic", os.environ["LITELLM_ANTHROPIC_MODEL"]),
]
model_list = [
    {"model_name": virtual, "litellm_params": {
        "model": routes[0].deployment_model,
        "api_key": os.environ["OPENAI_API_KEY"],
    }, "model_info": {"id": "llmrouter-mini-openai"}},
    {"model_name": virtual, "litellm_params": {
        "model": routes[1].deployment_model,
        "api_key": os.environ["ANTHROPIC_API_KEY"],
    }, "model_info": {"id": "llmrouter-sonnet-anthropic"}},
]

bridge = LiteLLMBridge(
    virtual_model=virtual,
    routes=routes,
    model_list=model_list,
    sidecar=SidecarClient(
        os.environ.get("LLMROUTER_DECIDE_URL", "http://127.0.0.1:8787/decide"),
        token=os.environ.get("LLMROUTER_SIDECAR_TOKEN"),
        deadline_s=0.75,
    ),
    # Independently generate a persistent random 32-byte or larger secret,
    # store it in an operator secret manager, and distribute only to bridge hosts.
    namespace_key=bytes.fromhex(os.environ["LLMROUTER_NAMESPACE_KEY"]),
)

# Inside the application's authenticated request handler:
# 1. Verify the caller may use virtual and owns its session.
# 2. Independently compute the permitted exact model/backend pairs, including
#    all dynamic tenant/model, region, capability, spend and quota restrictions.
# 3. Reserve provider spend/usage and retain the authoritative checks.
# These illustrative values are NOT client-supplied JSON or metadata.
scope = AuthorizationScope(
    tenant_id="authenticated-principal-id",
    session_id="verified-owned-session-id",
    allowed_pairs=frozenset([routes[0].pair]),
    max_cost_usd=0.01,    # routing estimate hint, not budget enforcement
)
result = await bridge.acompletion(
    model=virtual,
    scope=scope,
    messages=[{"role": "user", "content": "Explain cache affinity."}],
    max_tokens=128,
)
```

The only public entry point is `acompletion` on the bridge. A host that wants
ordinary fixed-model requests must keep its existing separately authenticated
path. This is not a global hook for every model. Do not expose the internal
LiteLLM Router to clients; do not turn client metadata, unverified tenancy or
arbitrary JSON into an AuthorizationScope.

For streaming, request `stream=True` and consume the returned LiteLLM async
iterator. No retry/fallback is requested, including mid-stream continuation.
The host owns cancellation, downstream streaming and charging for partial
results. Only text messages (`system`, `developer`, `user`, `assistant`) and
the adapter's explicit arguments are accepted. Tool calls, tool messages,
multimodal blocks, Responses API, embeddings and sync calls are not supported
by this initial integration; do not silently reroute such requests.

## How routing stays within the authorization boundary

1. Only the named virtual group is eligible for this adapter; the host
   independently authorizes the caller and obtains its allowed model/backend
   pairs. An empty allowlist is denied before making a routing call.
2. Each concurrent request receives isolated trusted context. Client metadata
   is ignored. A keyed tenant namespace ensures different principals sharing
   the same session string do not share sidecar session affinity; an absent
   session gets a unique per-request key. Use separate sidecars for distinct
   security domains requiring isolation of aggregate learning and traces.
3. The plugin intersects the actual LiteLLM candidate list with the authorized
   pair mapping, and sends a nonempty model allowlist to `/decide`. v1 cannot
   express backend allowlists, so a model returned with an ineligible backend
   is rejected. An opt-in exact-pair extension is described below. Neither
   route candidates nor fallback models are ever widened.
4. The operator-owned sidecar endpoint receives a bounded payload (chat text,
   opaque correlation/session/client keys, routing constraints). No provider
   API keys, caller authorization headers, raw user/session identifiers, or
   arbitrary request metadata are forwarded. An explicit TLS/authenticated
   endpoint is required off-loopback. Proxies from the environment and HTTP
   redirects are disabled; requests and responses are bounded and each
   decision has a wall-clock deadline.
5. Revalidate the selected exact pair against the current intersection. Narrow
   the plugin candidate list to the one matching provider deployment. Let
   LiteLLM's ordinary filter/selection and execution path act on it. If it
   cannot serve the request, fail the request. There is no automatic unsafe
   bypass to the unfiltered virtual model, even on a sidecar timeout.

The bridge logs no prompts or credentials and reports sanitized sidecar errors.
**Plaintext prompt content must be sent to the private decision sidecar** for
its classifiers/cache estimates. The host must enforce its own data handling
rules, set LiteLLM's logging/telemetry to a privacy-preserving configuration,
disable prompt-bearing sidecar traces, and prevent unauthorized access to
either service, their storage and metrics. LiteLLM's own callbacks, provider
response/errors, and any gateway logs remain the host's responsibility.
The bridge does not reserve cost, authenticate users, or replace rate limits.

## Opt-in exact-pair eligibility extension

The legacy default works with existing v1 sidecars. If the deployed sidecar
implements the additive `allowed_pairs_v1` capability, enable it explicitly
during asynchronous application setup:

```python
verified_sidecar = await SidecarClient(
    "http://127.0.0.1:8787/decide", token=os.environ["LLMROUTER_SIDECAR_TOKEN"],
).with_exact_pairs()
# Pass verified_sidecar as the bridge's sidecar parameter.
```

This makes a bounded, authenticated GET to the same origin's `/healthz`. If the
sidecar does not advertise the capability, negotiation fails and the original
client is unchanged. The negotiated client sends non-empty
`constraints.allowed_pairs` alongside the legacy model list on each decision.
Each successful decision response must also include the exact
`allowed_pairs_v1` token in its `X-LLMRouter-Capabilities` header: a health
check may have reached a different replica of a mixed-version fleet. Missing
proof denies the request, not an implicit downgrade. Re-negotiate whenever
the sidecar deployment changes. Exact-pair capability is only a routing
optimization: the adapter always independently validates the selected pair,
even when proof is present, so no authorization depends on the sidecar's claims.

## Integration boundaries and follow-ups

* The general SDK `Router(plugins=[...])` hook is supported. LiteLLM Proxy YAML
  exposes candidate-narrowing plugins specifically inside its complexity
  router's chosen tier, not as a general replacement for all deployment
  selection. This adapter does not advertise a drop-in Proxy YAML plugin or
  rewrite a model name in a post-authorization callback. Doing so could change
  the model after the gateway's policy checks. A Proxy integration needs
  end-to-end authenticated eligibility and fail-closed verification.
* v1 records the planned recommendation. It does not provide a reliable
  idempotent actual execution/usage feedback transaction. This adapter never
  invents `observed_usage`, feeds recommended pairs back as actual execution,
  or treats suitability/cost estimates as billing. Wire a future actual per-
  attempt outcome hook (planned decision ID, actual pair, stable event ID,
  counters, latency) only after the sidecar and gateway agree on the versioned
  contract. Streaming/failed/cancelled attempts need separate accounting.
* Because v1 only accepts model allowlists and cannot distinguish deployment
  identity beyond pair IDs, an unavailable/mismatched backend can cause a
  safe false negative (denied route) when the exact-pair extension is not
  enabled or is unavailable.
* Operations using richer request features need corresponding routing metadata,
  authorized eligibility, and actual SDK verification before enabling them.
