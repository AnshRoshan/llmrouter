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

The same suite includes `test_quota_rejection_and_host_restored_eligibility`:
A serves turns 1–2; on turn 3 its **actual loopback HTTP 429** ends that SDK
call. The host starts a fresh B-only call for the same logical turn, keeps B
as the sole eligible pair on turn 4, then restores eligibility to A and B
on turn 5. Each of the six calls has its own redacted CLI decision and exactly
one endpoint arrival. A successful SDK deployment ID must match that endpoint;
the cheaper unauthorized C must see zero traffic. Restoring A does **not**
require selecting A. This tests host-declared eligibility, not autonomous
SDK cooldown expiry, native-policy parity, provider billing, or client delivery.
A separate negative control keeps turn 5 B-only even after an actual
`Retry-After: 0` response; only on turn 6 does the host restore A. A retry
delay is not a grant of eligibility ([RFC 9110 §10.2.3](https://www.rfc-editor.org/rfc/rfc9110#section-10.2.3)).
Native retries and fallbacks remain disabled; there is no outcome feedback.
Set `LLMROUTER_PRINT_QUOTA_TRACE=1` when running the loopback suite above to
print the observed per-turn backend/status ledger for both episodes.

The early-close test pauses the synthetic provider after its first non-empty
text delta. It closes the pinned SDK stream with `await stream.aclose()` while
the provider is still paused, then checks that a normal request succeeds.
The two requests must produce exactly two HTTP calls to the primary and
none to the alternate or denied backend.

The fixture's token counters use word counts and a toy backend-local cache
for repeated exact system prefixes. These are **synthetic fixture values**,
not model tokenizer measurements, actual provider cache hits, real costs,
or measured model quality. No paid API credentials or requests are used.
All listeners bind to IPv4 loopback and are stopped on test completion; the
same path-filtered SDK CI also runs this test. This does not test LiteLLM Proxy
YAML, a full deployed gateway, external providers, production load or actual
quality/cost gains.


#### Matched turn-four quota recovery control (#123)

Run the additional real SDK and CLI loopback comparison:

```sh
python -B -m unittest discover -s integrations/litellm/tests -p test_quota_turn4_control.py -v
```

The three independent episodes use an explicitly narrowed common lead-in:
A serves turns 1–2, then A returns HTTP 429 on turn 3 and a **new B-only
host call** serves that turn. A is more expensive throughout; this is not
a claim that the unmodified router would spontaneously choose A at entry.
The host restores A+B before turn 4. The scripted stay and switch policies
narrow the pool to B and A, respectively, for the last two turns. The
unmodified post-reset control passes both pairs to the actual CLI on turns
4–5, observing its choice without prescribing it.

Each arm asserts five successful logical turns and six HTTP provider
attempts. It correlates exact serialized allowed pairs and the opaque
request ID at the sidecar transport boundary with an actual CLI decision,
the single independent provider endpoint arrival and HTTP status, and
the SDK's returned deployment ID and text marker for each successful call.
The synthetic fixed tariff is 3 units per successful A call, 2 per B call,
and explicitly zero for the rejected A call. The scripted stay costs 12
units and switch-back costs 14; the unmodified post-reset arm reports its
observed route and fixture total in the `QUOTA_TURN4_CONTROL` ledger.
Provider cache reads and SDK response caching are disabled for this control.

This is a host eligibility and local execution comparison, not a native
LiteLLM fallback, autonomous cooldown reset, full Proxy, downstream
delivery, real provider billing, measured cost savings, or quality claim.
All calls are synthetic loopback; the local proof uses a loopback-only
network namespace while the existing SDK CI is not an OS network sandbox.

### Shared text-chat golden fixture (#111)

The [shared synthetic fixture](../fixtures/text-chat-golden-v1.json) used by
the pinned Bifrost host is also exercised by this pinned SDK bridge:

```sh
python -B -m unittest discover -s integrations/litellm/tests -p test_golden_text.py -v
```

This is a new test-only adoption, not a production gateway integration. It
loads the same invented fleet and exact symbolic pairs and the same four
ordered plain-text messages (including Unicode, newline, spacing and quotes),
temperature .25, output-token limit 37, and nonstreaming control. The actual
Python CLI and pinned LiteLLM 1.115.1 SDK run in a disposable synthetic child,
with two independent local OpenAI-compatible provider endpoints and explicit
one-to-one SDK deployment IDs. Symbolic `openai` and `anthropic` backends both
map to those local mocks, not to real provider accounts. The test verifies:

* The full host-declared pair set selects the expected `gpt-frontier-class/openai`
  pair. A separate B-only host scope excludes that cheaper pair and selects
  `claude-sonnet-class/anthropic`. Each invocation has one actual /decide POST;
  a bounded forwarding HTTP transport retains the same actual CLI response
  including its capability proof, and its request ID/pair matches the redacted
  decision trace. The successful SDK deployment ID, exact mock model/endpoint
  and response agree independently; each invocation makes exactly one provider
  POST to the selected endpoint and zero to the other.
* All role/content strings and order reach the actual local provider, with
  `temperature:0.25`, `max_tokens:37`, and no streaming execution. The honest
  pinned-native difference from [Bifrost](../bifrost/README.md) is its OpenAI-base
  output-limit field `max_completion_tokens`. Neither gateway's ordinary
  text-only decision input carries those generation controls.
* The sidecar receives opaque scope IDs, not raw host tenant/session or provider
  credentials; the provider receives no router token or raw/opaque routing
  scope IDs. Stable synthetic ASCII marker, full decoded text/escaped variants
  and fake credentials are absent from the captured redacted trace. This is
  a bounded fixture observation, not a general redaction or security proof.
* A non-text image message is denied by the bridge before decision/dispatch.
  The common function-tool option is **not expressible** through this typed
  `acompletion` signature; a call with that keyword is refused before any
  traffic, not tested as native provider tool authorization. Both controls
  leave all arrival counters and the trace unchanged.

The provider wire capture is explicit, bounded and in-memory only; it is not
added to the normal fixture's usage/counter records. The disposable child
uses offline SDK settings, fake credentials, and in-process literal-loopback
DNS/connect guards. Local verification ran inside an additional isolated
loopback-only network namespace; the ordinary SDK CI test is not an OS
sandbox. The same existing CI workflow runs this shared fixture when either
its contents or SDK tests change. No new SDK dependency or core runtime
behavior is introduced.

The shared fixture now has verified pinned Bifrost native, LiteLLM SDK,
and [Agentgateway native](../agentgateway/README.md#shared-text-chat-golden-fixture-111-pinned-native-proof-verified)
witnesses for their stated synthetic text paths.
Native Bifrost grants, the SDK's trusted host-supplied scope, and Agentgateway's
static pool are not equivalent authorization mechanisms. This is not LiteLLM
Proxy HTTP authentication, client final-delivery acknowledgement, streaming
conformance, cache savings or real latency/quality/cost evidence.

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

The legacy v1 public entry point is `acompletion` on the bridge (the separately negotiated v2 interface is below). A host that wants
ordinary fixed-model requests must keep its existing separately authenticated
path. This is not a global hook for every model. Do not expose the internal
LiteLLM Router to clients; do not turn client metadata, unverified tenancy or
arbitrary JSON into an AuthorizationScope.

For streaming, request `stream=True` and consume the returned LiteLLM async
iterator. No retry/fallback is requested, including mid-stream continuation.
The host owns cancellation, downstream streaming and tracking any charges
for partial results. Closing the iterator locally does not establish whether
a remote provider stopped generating or billed for the partial response.
Streaming makes no v2 final delivery or affinity claim.

Only text messages (`system`, `developer`, `user`, `assistant`) and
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

## Opt-in v2 authoritative delivery receipts (non-streaming)

For the first controlled execution seam, the pinned SDK supports explicit
OpenAI-compatible deployments (`openai/...`) with native retries and all
fallbacks disabled. This is a separate **session-stateless** mode; it does not
pin sessions, change health/cache learning, or update legacy cost counters.
Keep v1 for sticky affinity. Launch one trusted private, authenticated sidecar
with `--outcomes-v2`, and ensure the same process receives the plan, attempt,
and final receipts (do not round-robin these requests across independent
ledgers). The negotiated client requires `allowed_pairs_v1`, `outcomes_v2`,
and `outcomes_final_v2` on health discovery and **every successful v2
response**. Missing proof denies use; there is no v1 fallback.

Configure the bridge as above, but use `await SidecarClient(...).with_outcomes_v2()`
instead of `with_exact_pairs()`. V2 rejects non-OpenAI-compatible deployments,
mock responses, provider option overrides, and nonzero SDK retries; use
explicit `model_info.id` plus the supported provider model, **explicit**
canonical API base (HTTPS or literal loopback for tests), explicit trusted
provider key (do not rely on ambient SDK credential resolution), timeout, and
`max_retries: 0`. A native deployment ID proves the configured logical
deployment, not its physical server, region, or number of network hops.

The pinned SDK's default HTTP transport follows redirects even where native
retry/fallback counters are zero: a 307 could forward prompt content outside
the intended endpoint. This seam requires **a fresh dedicated SDK process**
with trusted canonical redirect-free provider endpoints and a no-redirect,
no-environment-proxy session installed at startup, before any LiteLLM
clients are constructed. The bridge does not change LiteLLM's globals,
mutate SDK internals, or replace the gateway's egress policy. Use the
[SDK host custom HTTP client setting](https://github.com/BerriAI/litellm-docs/blob/main/docs/providers/openai.md#set-ssl_verifyfalse)
with TLS verification left enabled:

```python
import httpx
import litellm
# One host-owned session before any SDK clients are constructed; close at
# host shutdown after all calls finish. Do not change it during serving.
litellm.aclient_session = httpx.AsyncClient(follow_redirects=False, trust_env=False)
# Construct the v2 bridge with trusted_redirect_free_endpoints=True.
# Only opt in to openai_usage_compatible=True when the entire fleet's
# OpenAI-compatible counters have the inclusive-read/no-separate-write
# semantics described below.
```

The flag explicitly attests that the host provisioned this environment.
V2 refuses missing/unsafe sessions at bridge construction and refuses
a replaced/changed/closed session at invocation. Previously cached SDK
clients could bypass a newly changed global; never enable this mode in an
already-running SDK process with unverified clients. Keep global SDK
configuration, plugins, callbacks, credential mapping, caching and egress
trusted. The host must not place caller authentication or tenant-specific
cookies on the shared SDK session; isolate provider cookie state where
required. This does not prove all upstream server/proxy behavior or impose
regional residency on the network. Do not expose the Router or these
objects to API clients.

```python
# After the same authenticated host scope and budget checks shown above:
pending = bridge.begin_v2(
    model=virtual, scope=scope, messages=[{"role": "user", "content": "Hello"}],
    max_tokens=128,
)
result = await pending.acompletion()   # exactly once; non-stream text chat
# If the initial receipt's acknowledgement was lost, retry without another
# model request. This is optional before delivery; success finalization also
# retries the exact attempt event when needed.
await pending.retry_attempt_receipt()

# Here the trusted application actually delivers this exact SDK result.
# For example, perform and await its own downstream delivery operation;
# the bridge cannot infer it from returning a result or HTTP status.
# ONLY after the host observes successful delivery:
await pending.finalize_delivery("succeeded")
# If delivery failed or the client disconnected, instead select "failed" or
# "cancelled"; do not report succeeded simply because the upstream completed.
```

`begin_v2` creates a one-shot host-only handle, so the host may retain it even
if SDK execution raises or is cancelled. A verified non-stream response is
accepted as an upstream successful attempt only when the native LiteLLM
response deployment identifier (`_hidden_params.model_id`) maps uniquely to
the locally authorized, narrowed pair, its model group matches, and native
retry/fallback counters prove no router retries/fallbacks. The bridge rejects
unattributed/mismatched or cached results rather than inventing actual
execution. No provider-returned model string, recommendation, HTTP status,
or logging callback is a final winner. In v2 the provider SDK's retry count
is also explicitly zero. The host must not mutate response attribution or
invoke the internal Router outside the bridge.

Successful-attempt feedback contains opaque request, decision, event and
attempt IDs and the actual logical deployment pair. Usage is omitted unless
the operator explicitly opted into compatible usage semantics for the fleet.
For that OpenAI-compatible contract, explicit inclusive prompt tokens minus explicit
cached tokens, completion tokens, cached tokens, and zero separately billed
cache writes, and non-additive cache misses (ordinary input in this
included-read contract). LiteLLM fills absent prompt/output/total with zero,
so a zero in any of those three normalized counters is ambiguous and usage
is omitted; known cached=0 with consistent positive totals remains valid.
Missing, inconsistent or incompatible cache-write counters omit usage
entirely; no fake zero for unknown usage, no modeled USD or invoice claims. The initial integration does not attribute failed or
cancelled upstream attempts without verified actual execution evidence. On
execution failure/cancellation after a valid plan, it best-effort reports
a final no-winner result and preserves the host's exception/cancellation.
Rejected or ambiguous plans may not have a usable decision ID, so must
not produce invented feedback. A successful request that the host fails
to deliver retains its successful attempt receipt but has no final winner.

If acknowledgement of an attempt or final receipt is lost, retain this
handle. The retry methods resend the **same immutable bytes and event IDs**;
they do not execute the model again. `attempt_recorded` and
`final_recorded` indicate acknowledged receipt, not learning or durable
billing. A final result cannot be changed once chosen; success requires an
already verified successful attempt and its acknowledgement. A repeated
same-outcome call may complete a pending receipt, but never emits a second
distinct event. An initial attempt receipt outage does not discard a verified
completion; the host decides whether to deliver it. Retry
`finalize_delivery` with the original outcome on a bounded temporary
failure, and surface unresolved receipts to trusted host operations. If the
sidecar restarts, the ledger expires, or the host loses the in-memory handle,
these receipts cannot be recovered by this adapter. No durable queue or
distributed delivery guarantee is claimed.

The SDK's actual loopback test uses synthetic provider counts and exercises
successful final delivery, host non-delivery, real HTTP failure, cancellation
after upstream arrival, rejected/mismatched identities, and lost receipt
acknowledgements after sidecar acceptance without repeat provider execution.
A real 307 fixture verifies the configured no-redirect SDK session sends
zero POSTs—even unauthenticated—to the other endpoint.
Run with `python -B -m unittest discover -s integrations/litellm/tests -p test_outcomes_v2.py -v`.
Streaming, multi-attempt attribution, other provider cache semantics, and a
real downstream transport require separate integration and verification.

## Dedicated private authoritative affinity v2 (separate opt-in)

The separate opt-in service is not the
stateless `with_outcomes_v2()` mode, nor v1 sticky routing. It uses a private
single-service process and its process-local bounded coordinator under a
trusted operator canonical identity namespace. Only enable for an
authenticated host that can independently verify explicit session ownership
and the actual delivered result; no multi-writer/shared state claim.

Start the private service using `--authoritative-affinity-v2
--identity-scheme canonical-v2 --identity-namespace <trusted> --token <secret>`
with literal loopback binding, and see the [private wire contract](../../docs/authoritative-affinity-http.md).
It does not accept legacy or stateless outcome paths, state file reuse, or
caller-controlled identity configuration.

Use the same fresh SDK host setup, explicit safe no-redirect/no-proxy session,
redirect-free trusted OpenAI-compatible endpoints and model/provider mapping
described for stateless v2. The sidecar client must have a bearer token and
a literal loopback endpoint. Negotiate the distinct mode:

```python
affinity_sidecar = await SidecarClient(
    "http://127.0.0.1:8787/decide", token=operator_sidecar_token,
).with_affinity_v2()
# Build your LiteLLMBridge with affinity_sidecar and the same explicit
# trusted_redirect_free_endpoints=True, openai_usage_compatible=True only
# if the configured fleet actually supports those usage semantics.
pending = bridge.begin_affinity_v2(
    model=virtual,
    scope=scope,  # verified explicit owned session is mandatory
    messages=messages,
    max_tokens=128,
)
result = await pending.acompletion()
await pending.retry_attempt_receipt()
# ONLY after observing delivery of this exact verified SDK response:
await pending.finalize_delivery("succeeded")
receipt = pending.affinity_final_receipt
```

The authenticated application derives the opaque tenant-scoped session HMAC
from its stable independent namespace key and verified session identity.
Only `session_ref` (64 hex characters), never raw tenant/session IDs,
client-supplied scope, canonical digests, or session state, goes to the
server, which derives canonical routing identity itself. An absent session
or mismatched service mode is denied rather than routed differently.
Keep tenant/domain-specific sidecar configuration and token private; the
capability proves the service mode, not an independent tenant authentication.

Every successful plan and receipt must prove **all** of
`canonical_identity_v2`, `authoritative_affinity_v2`, `allowed_pairs_v1`
on the same response, with no stateless outcome capability. The paths are
`/decide/v2/affinity`, `/feedback/v2/affinity`, and
`/feedback/v2/affinity/final`. The plan still supplies only a recommendation;
`affinity_reused_session` exposes the server's prior live-session indicator,
not a provider cache hit. The same logical deployment attribution and actual
delivery boundary govern finalization as in stateless v2. Attempt and final
receipts use the original immutable IDs/bodies; if acknowledgements are lost,
retry the receipt only, not routing/SDK execution. A lost plan acknowledgement,
session busy, identity conflict, expiry, or missing capability must fail
closed; never silently fall back to a stateless or legacy path.

The read-only `affinity_final_receipt` distinguishes authoritative final
acceptance from mutation: `bootstrapped` and `recorded` record a logical
turn, while `learning_applied` only means a usable actual cache observation
was incorporated. `stale_generation`, `expired_session`,
`session_changed`, `route_mismatch`, `not_succeeded` or
`ambiguous_winner` are accepted no-mutation final receipts. A
`replayed` receipt confirms idempotent acceptance of the same result;
it does not assert the first delivery updated learning. Failure or cancellation
never reports a served winner. If the sidecar process stops, its pending
replay protections and session state are lost; no durable guarantee.

Keep mixed/unknown provider cache counters absent; only opt in to the
verified normalized OpenAI included-cache/no-separate-write semantics covered by
the earlier v2 section. Identity hashes cannot guarantee provider cache
portability, actual quality, physical region, or any cost savings. This
integration is controlled non-stream text chat only; no tool, multimodal,
retry, fallback or automatic migration claim.

The end-to-end test `python -B -m unittest discover -s integrations/litellm/tests -p test_affinity_live.py -v`
uses the actual configured Python affinity CLI and the pinned SDK with local
mock HTTP providers. It checks first-delivered bootstrap, repeated same-session
cache observations, lost final acknowledgement and exact replay, the next
pinned candidate's actual weighted cache observation, and no mutation from
host non-delivery, alternate served pair, changed canonical controls, late
finalization, or cancellation. The fixture counts are synthetic, not measured
provider caching, external quality, or spend. The server's own cross-runtime
CLI suite covers the corresponding private HTTP contract in Python and Node.

## Controlled completed-attempt timing proof

The test-only [timing seam verifier](tests/test_latency_timing.py) exercises the
pinned LiteLLM SDK's existing non-stream, one-attempt `OutcomeCall` path with
the actual sidecar CLI and delayed local HTTP responses. It demonstrates a
possible host-owned source for trusted exact-pair p50 observations ([#122](https://github.com/AnshRoshan/llmrouter/issues/122)),
without changing the bridge, exposing a timestamp on the wire, or collecting
production metrics.

Run in the same isolated environment as the pinned SDK integration tests:

```sh
python -B -m unittest discover -s integrations/litellm/tests -p test_latency_timing.py -v
```

- A fixture wrapper measures monotonic time immediately before the real SDK
  invocation and at buffered native result return, and retains it **only
  after** the existing actual-deployment, plan/authorization, zero-retry,
  zero-fallback and no-response-cache checks pass. Independent loopback
  arrival and release gates must lie inside that span. This includes routing
  and SDK work plus the response, not only provider processing; it excludes
  sidecar receipt retries and client delivery. A completed attempt that the
  host subsequently fails to deliver remains an attempt, not a delivered
  success.
- Two explicitly allowed routes are exercised twice with the same synthetic
  buffered-chat request envelope. A small test ledger binds each verified
  attempt ID to the trusted host's opaque scope, source epoch and cohort.
  Receipt replay cannot add a sample. Another authorized tenant's completed
  attempt, denied routes, provider errors, cancellation, invalid attribution,
  retries/fallback markers and cache markers cannot enter that cohort.
- All rows use one explicit common completion window `[start,end)` in the host
  monotonic clock domain. The fixture computes nearest-rank p50 per pair
  (duration converted to integer milliseconds by flooring), requiring at
  least two comparable samples per currently authorized pair. Incomplete or
  cold coverage, out-of-scope pairs, wrong source epoch/cohort and expired
  windows yield no snapshot, not a made-up zero. The window age follows its
  end, not acceptance or receipt replay.

This is a local verification harness only, with no production collector,
cross-process clock mapping, live gateway adapter, cache-locality signal, or
statistical confidence guarantee. It does not plug metrics into the router
or claim a measured production latency improvement. In particular LiteLLM's
native latency-based routing's normalized latency/streaming time-to-first-token
are different quantities from this host-completed-attempt duration. A future
integration must establish the actual trusted collector, fresh request-frame
binding, source and scope identity, comparable cohort definition, clock
mapping and bounded retention before consuming an observation in scoring.
The ordinary CI test uses literal loopback HTTP endpoints, offline SDK settings,
and in-process guards on Python's socket `getaddrinfo`, `connect` and
`connect_ex` calls. These guards are not an OS-level network sandbox and
cannot constrain arbitrary native networking. For local verification, run in
a loopback-only network namespace or equivalent isolation. The local proof
was rerun with only the loopback interface and no external route; the standard
CI workflow does not provision that namespace.

## Integration boundaries and follow-ups

* The general SDK `Router(plugins=[...])` hook is supported. In pinned 1.115.1,
  [Proxy configuration source](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/proxy/proxy_server.py#L7561-L7602)
  also resolves dotted-path `router_settings.plugins` into Router plugins,
  separately from `complexity_router_config.plugins` inside a selected tier.
  Existence of the configuration hook is not verification of a drop-in Proxy
  integration. The [pinned plugin host](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/router_rust/steps/plugins.py#L38-L84)
  obtains provider-model strings from the model-group registry, without
  passing the caller's team ID, and
  [runs them before strategy/deployment selection](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/router_rust/steps/prerouting.py#L848-L864).
  Thus `candidate_models` is neither an independently authorized exact-pair
  list nor proof of current native budget, cooldown, health or team eligibility.
  Duplicate provider strings cannot identify distinct deployment IDs.
  The pinned SDK mock-only `test_proxy_plugin_boundary.py` exercises this:
  the plugin sees a blocked deployment before native denial; identical provider
  strings yield different native exact IDs under opposite native blocks; and
  synthetic team metadata results in different native access despite the same
  plugin list. These are SDK decisions in a disposable mock-only child, with
  Python DNS/connect guards; the fixture does not leak its SDK cost entries or
  callback holders into the rest of the test suite. The local verification also
  ran in a loopback-only network namespace; the standard test is not an OS sandbox. It is not real Proxy
  authentication, provider dispatch or authorization proof.
  Until [#127](https://github.com/AnshRoshan/llmrouter/issues/127) verifies
  authenticated Proxy eligibility and native fallback/budget ordering end to
  end for a static one-to-one configured pool, do not install this bridge as
  a Proxy YAML plugin or rewrite a model after policy checks. Native rejection
  after an early narrowing is not evidence that the narrowed pool was authorized.
  A second mock-only control in the same test examines the
  [pinned exact-deployment filter callback](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/router_rust/steps/callbacks.py#L554-L587).
  Unlike the provider-string plugin, it receives distinct logical IDs even
  for the same provider-model string. Native blocked/team/cooldown controls
  restrict its input, and injecting an ID outside the original callback-stage
  cohort is refused. But registration order matters: an early callback sees
  both synthetic deployments, one of which has exceeded its local native
  deployment budget; the native limiter then leaves only A for a manually
  appended late callback. Narrowing to B early fails before the late callback.
  The native stage's [final ID intersection](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/router_rust/steps/callbacks.py#L888-L916)
  is against its original cohort. In a deliberately adverse synthetic control,
  a trusted late callback can reintroduce the removed B and obtain its mock
  result. A fixture-only guard instead rejects a return outside the current
  callback input. A proposed adapter must only narrow the current exact-ID
  list, not reuse saved records, and must establish native ordering at the
  authenticated host for every attempt. SDK deployment records can contain
  credentials; never forward or serialize them. This witness uses only
  synthetic mock responses, direct SDK metadata, local budget/cooldown state,
  and a disposable child with DNS/connect guards. It demonstrates neither an
  external-user authorization bypass nor actual provider dispatch, authenticated
  Proxy order, native fallback behavior, or a supported production plugin.

  A third pinned SDK mock-only control exercises the distinct
  [complexity-tier plugin](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/router_strategy/complexity_router/complexity_router.py#L3146-L3195)
  on an `auto_router/complexity_router` marker. Its candidates are configured
  **tier model-group names**, not logical deployment IDs. The same single group
  is seen under two opposite native deployment blocks; two distinct mock IDs
  win, even though they share the same provider-model string. Empty output is
  refused even with an explicit default model. In a deliberately adverse
  control a **trusted plugin** replaces that given group with a separately
  configured explicit group outside every tier, and the actual SDK returns
  that group's mock deployment. A fixture guard refuses the expansion instead;
  an ordinary explicit request to that group bypasses the marker's plugin.
  Thus the tier hook cannot establish an authorized exact deployment cohort,
  and the proposed adapter must independently bind and only narrow the current
  trusted pool. These are six isolated SDK mock decisions/denials with no
  provider calls, retries, fallback, cache, paid classifier, compaction or
  external credentials. They do not demonstrate an external-user authorization
  bypass or an authenticated Proxy deployment.

  In the [pinned pre-routing path](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/router_rust/steps/prerouting.py#L896-L928)
  the host authorization step precedes the strategy. The
  [member auto-router check](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/proxy/auth/auto_router_checks.py#L23-L63)
  is specific to member routers, requires an authenticated team and a database,
  and is not an authorization proof for an operator-configured static marker.
  A real Proxy process, its separate dependencies and native authenticated
  model/budget/fallback policy still require independent evidence. Do not use
  no-auth mode, a master key or disabled common checks as substitutes. Run
  this and the earlier SDK controls from the repository root with the pinned
  optional SDK:

  ```sh
  python -B -m unittest discover -s integrations/litellm/tests -p test_proxy_plugin_boundary.py -v
  ```

* v1 records the planned recommendation. It does not provide a reliable
  idempotent actual execution/usage feedback transaction. This adapter never
  invents `observed_usage`, feeds recommended pairs back as actual execution,
  or treats suitability/cost estimates as billing. The explicit stateless v2
  seam above binds an actual provider result to the plan and validates controlled
  non-stream success and final host delivery; full streaming/failed/cancelled
  attempt attribution remains separate.
* Because v1 only accepts model allowlists and cannot distinguish deployment
  identity beyond pair IDs, an unavailable/mismatched backend can cause a
  safe false negative (denied route) when the exact-pair extension is not
  enabled or is unavailable.
* Operations using richer request features need corresponding routing metadata,
  authorized eligibility, and actual SDK verification before enabling them.
