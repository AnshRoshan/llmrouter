# Optional Bifrost routing integration (experimental)

This Go plugin is a **decision adapter**, not a gateway. The caller sends a normal Bifrost chat request with the bare virtual model `llmrouter-auto`. The plugin asks the existing authenticated llmrouter `POST /decide` endpoint for a symbolic model/backend pair, validates its configured deployment mapping and the caller's resolved Bifrost grant, and sets the Bifrost provider and model. Bifrost owns credentials, request transport, streaming, retries, budget/rate-limit enforcement and observability. Explicit models (including explicit provider/model routes) are untouched.

## Version and building

This prototype targets **Bifrost HTTP transports v2.9.2**, **Bifrost core v1.21.0**, and **Go 1.27.4**, as specified in [the pinned transport manifest](https://github.com/maximhq/bifrost/blob/transports/v2.9.2/transports/go.mod). The [plugin API](https://docs.getbifrost.ai/plugins/writing-go-plugin) provides the once-per-request `PreRequestHook` and per-attempt `PreLLMHook`.

For local development on Linux with CGO and the pinned Go toolchain:

```sh
cd integrations/bifrost
go test ./...
LLMROUTER_TEST_PYTHON=1 go test -v ./... # real Python /decide, including proof or old-server denial
# Optional: build npm/llmrouter with npm ci && npm run build, then:
LLMROUTER_NODE_SERVE_JS=../../npm/llmrouter/dist/serve.js go test -v ./...
# On a sidecar build expected to implement exact pairs:
LLMROUTER_TEST_PYTHON=1 LLMROUTER_REQUIRE_LIVE_EXACT_PAIRS=1 go test -v ./...
CGO_ENABLED=1 go build -buildmode=plugin -o /tmp/llmrouter.so .
```

**The standalone build is not a promise of ABI compatibility with arbitrary Bifrost binaries.** Go plugins require the host and plugin to agree on Go version, OS/architecture, CGO/C compiler, build tags/flags and the complete shared dependency graph. Build both together from the same pinned release using a dynamic-plugin-capable build of Bifrost. For example, put copies of `main.go` and `router.go` under `transports/llmrouter_plugin/` in a checkout of the pinned Bifrost tag and build the plugin using that transport module's dependency graph, with the same toolchain and flags as its host binary:

```sh
# From the pinned Bifrost source checkout (paths adapted to your environment)
mkdir -p transports/llmrouter_plugin
cp /path/to/llmrouter/integrations/bifrost/{main,router}.go transports/llmrouter_plugin/
# API-only source checkout: if the generated dashboard is missing, embed
# a minimal placeholder for this test-only host (not a production UI build).
mkdir -p transports/bifrost-http/ui
test -e transports/bifrost-http/ui/index.html || printf '<!doctype html><title>API smoke</title>\n' > transports/bifrost-http/ui/index.html
cd transports
GOWORK=off CGO_ENABLED=1 go build -mod=readonly -trimpath -buildmode=plugin -o /absolute/path/llmrouter.so ./llmrouter_plugin
GOWORK=off CGO_ENABLED=1 go build -mod=readonly -trimpath -o /absolute/path/bifrost-http ./bifrost-http
python3 /path/to/llmrouter/integrations/bifrost/smoke_bifrost.py \
  --bifrost /absolute/path/bifrost-http --plugin /absolute/path/llmrouter.so
```

Follow Bifrost's release-specific build instructions for its HTTP binary and use identical dependency/build settings for both. In particular, a statically linked gateway or an incompatible official image might not support this shared object. Rebuild and repeat a no-paid-traffic integration smoke test whenever Bifrost or Go is upgraded.

**Bounded full-host attempt:** the plugin built successfully inside the pinned Bifrost transport module (v2.9.2 commit `8dd4e5ce78e8571546a0020561ae66b141cc4ceb`, Linux amd64 Go 1.27.4, CGO and `-trimpath`, ~34 MiB). Compilation of the real HTTP host with the identical module graph hit its 240-second build cap (exit 124) before producing an executable. A second isolated attempt reused the completed plugin and warm dependency cache, with the same pinned source, Go, flags and module checksums, no module downloads, and four build jobs. Its 300-second host cap also expired (exit 124, 300.050 seconds wall time, 14m18.575s user and 8m0.557s system CPU). Cache size grew from approximately 916 MiB to 1.4 GiB; still no HTTP host executable. No real host/plugin load or Bifrost-managed upstream call, stream or fallback has been verified by either local attempt.

The dedicated [full-host workflow](../../.github/workflows/bifrost-host-smoke.yml) is a longer, bounded CI proof gate on adapter Go/dependency/harness changes and manual dispatch only, not every core change. It stages the adapter inside the immutable upstream transport commit, verifies the Go version, builds both host and plugin with identical module/compile settings, and runs the synthetic mock harness. An actual successful workflow log (see the recorded verification below) is required before treating it as end-to-end verification; merely providing a workflow does not establish production deployability. No binary is uploaded or published and no real provider credentials are configured.

The `smoke_bifrost.py` harness creates disposable local gateway state, a strict mock decision endpoint, two loopback-only mock providers with independent synthetic credentials, and explicit virtual keys. Its assertions cover virtual alias, actual pair-filtered tenant eligibility, distinct sidecar/provider credentials, explicit passthrough, denied pair, missing proof, mismatched pair, non-2xx response with valid proof, missing/invalid virtual key (zero upstream attempts), streaming and a gateway-configured fallback. **Hosted full-host verification succeeded.** On PR #62 head `50ff786195a723cdcfa8eefa1740c6522501538d`, [the pinned full-host job](https://github.com/AnshRoshan/llmrouter/actions/runs/51926011067/jobs/160544041771) built the ABI-matched Go 1.27.4 plugin (34 MiB, 34.251 seconds) and actual `bifrost-http` host (250 MiB, 183.070 seconds) and passed all seven smoke groups. The mock decision response selected the authorized pair and the real native gateway executed the intended mock endpoint, preserved explicit routes, streamed SSE, rejected invalid proofs/mappings and unauthorized virtual keys without upstream dispatch, and independently applied its configured fallback. This verifies the pinned API-only host/plugin and local synthetic HTTP provider path, not a generic Bifrost binary, production rollout, live providers, real cache savings, or complete outcome feedback. The real Python and Node sidecar decision contracts are separately exercised in the adapter hook suite.

### Combined configured CLI smoke phase

The same full-host workflow also starts the repository's actual Python CLI (`python -m llmrouter serve`), using the explicit [synthetic fleet](fixtures/local-fleet.json), a private loopback bearer token and `--trace-redact`. It reuses the already-built pinned host/plugin, starting a fresh disposable Bifrost instance for the CLI phase. With one symbolic model shared by two backends and a virtual key permitting only the more expensive B, it requires successful actual CLI capability negotiation plus two real B provider HTTP requests, zero denied A dispatch, and opaque same-session/distinct-request decision trace IDs. An explicit authorized B request must bypass the CLI. With a fresh full grant the real CLI plans A; the mock A returns 503, and the real Bifrost gateway's configured native fallback must serve B. The sidecar trace is compared independently against observed mock provider dispatch and native gateway attribution headers, not treated as execution or final-delivery proof. Trace data is synthetic and redacted. No package installation beyond the Python interpreter, real model credentials, paid traffic, outcome v2 or actual cache/economic/quality claim. All adversarial mock-decision groups remain in the same workflow and host build. Combined phase verification is recorded separately from the earlier mock-decision full-host run.


### First shared text-chat golden fixture (#111)

The [versioned synthetic fixture](../fixtures/text-chat-golden-v1.json) freezes
one portable, nonstreaming text-chat request: four ordered system/user/assistant/user
messages with literal Unicode, newline, quotes and spacing; temperature .25;
maximum output 37 tokens; two exact symbolic pairs and an explicit, invented
fleet. The symbolic pair IDs match Agentgateway's static example pool, but both
Bifrost native deployments here point only to local OpenAI-compatible mocks.
The [bounded loader](../fixtures/text_chat_golden.py) checks the fixture envelope,
strict JSON, text controls, exact pair bindings and the real core fleet parser.

After building the same pinned native host/plugin as above, run the separate
golden phase (the default smoke command continues to run the existing groups):

```sh
python -B integrations/bifrost/smoke_bifrost.py \
  --bifrost /absolute/path/bifrost-http --plugin /absolute/path/llmrouter.so \
  --golden-text-only
```

In a fresh fixed synthetic native configuration, with one fake key and endpoint
per route, retries/fallback/cache disabled, the test verifies:

* Full Bifrost grant: exactly one tapped actual CLI `/decide` POST with the
  complete text messages and exact allowed pair set, and the proof and selected
  `gpt-frontier-class/openai` pair from **that same** response. Its request ID
  agrees with the redacted decision trace; the full synthetic text and stable
  ASCII marker are checked after decoding trace values as well as on raw bytes.
  The independently observed mapped A provider makes exactly one inference POST,
  B zero; the synthetic response and native routing attribution agree with the
  selected pair. The native VK, raw session and fake provider keys stay out of
  the tapped decision request/headers, and the provider receives no router token.
* Full ordered role/content strings at the actual local provider, temperature
  .25 and `max_completion_tokens:37` (the pinned OpenAI-base converter maps the
  ingress `max_tokens` name); no streaming execution. The analogous native A-only
  virtual-key grant excludes B and produces the same one-attempt result.
* One ordinary function-tool request is refused by the existing text-only alias
  with the intended native 400 diagnostic and zero new decision/inference POSTs
  or decision-trace rows. No unsupported capability is added.

The new phase ran locally against the checksum-verified existing Go 1.27.4
host/plugin built at Bifrost commit `8dd4e5ce78e8571546a0020561ae66b141cc4ceb`
in a private loopback-only network namespace. The existing pinned full-host
workflow also invokes this phase explicitly, with no new build dependencies,
after the older smoke groups; hosted verification is separate and its normal
runner is not an OS network sandbox. Pure fixture/schema checks run in the
pinned hook workflow. All observations and credentials are synthetic.

**Adoption status:** Bifrost's pinned native host and the [pinned LiteLLM SDK
host](../litellm/README.md#shared-text-chat-golden-fixture-111) have been verified
on this shared fixture. Agentgateway adoption remains open under #111. The
A-only grant is a Bifrost-specific control (not equivalent to Agentgateway's
static pool or LiteLLM's B-only SDK-supplied scope). LiteLLM's scoped bridge
does not expose arbitrary tool-generation kwargs, and its pinned local
OpenAI-compatible transport uses `max_tokens` instead of Bifrost's
`max_completion_tokens`. Adopters must record declines versus not-expressible
inputs rather than pretending identical capability. Streaming and other
request shapes need their own evidence. This is not a final client delivery
acknowledgement, cache/quality/latency proof, equivalent production
authorization, or new runtime routing support.

### Optional native telemetry aggregate witness (#130)

The separate [`telemetry_smoke.py`](telemetry_smoke.py) fixture reuses the existing
mock providers, actual CLI and pinned native host/plugin, but enables the native
Prometheus telemetry plugin only in its own disposable synthetic configuration.
The default smoke harness remains unchanged with telemetry disabled. This is an
optional test, not a collector, new runtime integration or required CI phase.

Run its bounded reader's offline controls (25 invalid cases, including duplicate
samples, missing labels, swapped outcome/key attribution and invalid numbers):

```sh
python3 -B integrations/bifrost/telemetry_smoke.py --self-test
```

Build the ABI-matched host/plugin from the pinned transport revision above,
record their independently verified SHA-256 digests, then run inside a **fresh
private Linux network namespace containing only loopback**. For example, after
entering such a namespace and bringing up `lo`, with the reviewed binary paths and
recorded digests supplied as shell variables:

```sh
timeout -k 10s 100s python3 -B integrations/bifrost/telemetry_smoke.py \
  --bifrost "$BIFROST_BIN" --bifrost-sha256 "$BIFROST_SHA256" \
  --plugin "$PLUGIN_BIN" --plugin-sha256 "$PLUGIN_SHA256"
```

The witness checks artifact bytes and refuses other active interfaces/routes;
if private isolation is unavailable, skip the native test rather than using an
ordinary network namespace. Artifact hashes verify the supplied local bytes,
not independently the provenance of an arbitrary binary. No collector or model
credentials are needed. The local pinned host/plugin build at transport commit
`8dd4e5ce78e8571546a0020561ae66b141cc4ceb` was verified in exactly this isolated mode.

* Native management setup lock: an absent credential and an inference VK are
  refused with 401, a wrong setup token with 403, and the correct **synthetic**
  setup token permits the local scrape. This disposable bootstrap credential is
  not a recommendation for production metrics authentication.
* Fresh chat-counter baseline is absent. The single actual CLI decision is A;
  independent local HTTP capture verifies one A POST with 503, one B POST with
  200, and the matching Bifrost fallback response with mock usage (1 input,
  1 output, 2 total). The same decision's opaque ID matches its redacted trace.
* A fixed in-memory scrape subset verifies one error/hook observation at A's
  fallback index 0 and one success/hook observation at B's index 1. The native
  input/output token series are absent for failed A (not known zero usage), and
  each records 1 for B. Both groups have one retry-histogram observation with
  sum 0, and one upstream-duration observation. A stable second scrape and
  shutdown checks preserve the synthetic dispatch/trace counts.
* The observed raw metrics contain synthetic virtual-key identifiers and B's
  selected-key ID/name even with user labels disabled; failed A's selected-key
  labels are empty despite independently observed A mock authorization. No raw
  labels, credentials, response bodies or scrape bytes are emitted, retained in
  a metrics file, or forwarded. Known synthetic credential values, content and
  session markers are absent in the bounded scrape and redacted trace; this is
  not proof of comprehensive redaction. The pinned [metric dimensions](https://github.com/maximhq/bifrost/blob/core/v1.21.0/core/schemas/enrichment.go#L53-L85)
  also include other governance/identity fields, so a raw scrape belongs within
  the operator's private trust boundary, not a shared public incident console.

These are fixture-matched native aggregates, not per-request receipts. The
[pinned telemetry hook](https://github.com/maximhq/bifrost/blob/plugins/telemetry/v1.9.13/plugins/telemetry/main.go#L1518-L1541)
records asynchronously; its upstream counter is not universally a physical POST
count, retry observations are per hook group, and the duration covers native
outbound/read time (with retries), not end-to-end or client-delivery latency.
The [token counter](https://github.com/maximhq/bifrost/blob/plugins/telemetry/v1.9.13/plugins/telemetry/main.go#L1606-L1690)
can also emit zero when a successful response omits usage. Missing/zero series
must not be treated as priced zero, actual provider spend, cache evidence,
complete per-attempt attribution or final delivery. This fixture proves neither
real provider performance nor safe raw OpenTelemetry/logging export or a general
native-to-sidecar correlation contract. See the separate #73 final-delivery gate.

### Optional causal latency-attribution witness (#122)

Add `--latency-attribution` to the same pinned, hash-checked, isolated native
command above. This retains the exact A503/B200 fallback and scrape/trace
proof, but gates A's synthetic failure before sending any response bytes.
The gate holds for one second, with B's incoming POST count still zero. The
one successful B response names B and fallback index 1, yet its
`x-bifrost-upstream-latency-ms` header includes the held A interval. A single
local monotonic clock bounds the gate and the **whole interval from releasing
A to reading the buffered response**. The header must cover the A hold and
exceed that entire latter interval, allowing for its 1 µs rounding precision.
This is a causal exclusion, not a target for B's speed; if the latter interval
is too long to distinguish the possibilities, the witness is inconclusive
(exit nonzero, no success report). No exact wall-clock latency, throughput or
inter-run speedup is asserted. The script adds only synthetic timing bounds to
the normal summary, never raw response metadata.

The [pinned transport](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/lib/responseheaders.go#L378-L389)
reads the [whole-request upstream accumulator](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/schemas/upstreamlatency.go#L10-L28),
so attaching that header to the winning exact pair would charge earlier
failed-route time to it. The separately exposed
[`GetAttemptWindow`](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/schemas/upstreamlatency.go#L69-L133)
marks logical attempts using wall-clock start nanoseconds; its queue-wait zero
can also mean no dequeue. Neither establishes the trusted comparable monotonic
completed-single-pair timing contract in [#122's SDK](../../docs/trusted-latency-snapshot.md).
A separate trusted, generation-bound host seam is still needed. This synthetic
negative control is not a latency collector, cache/queue proof, provider retry
measurement, or final-delivery acknowledgement. It changes neither the default
smoke nor the original optional telemetry witness.

The arithmetic and strict response-header controls also run without binaries:

```sh
python3 -B integrations/bifrost/telemetry_smoke.py --self-test --latency-attribution
```

### Optional native quota-shaped fallback and affinity regression (#123)

[`quota_affinity_smoke.py`](quota_affinity_smoke.py) is a bounded, keyless native
regression for the same pinned host/plugin. It uses isolated synthetic local
providers and fresh gateway state per arm. The real native virtual key grants
both exact pairs on every turn; the provider A mock returns one 429 on turn 3
of a five-turn episode and then becomes available again. This models a temporary
provider rejection, **not** a native grant/eligibility update or an actual
provider's quota reset. Both scripted arms share the same initial messages and
A, A, A429→B200 dispatch history. The synthetic ledger charges only successful
A/B attempts three/two units respectively, and explicitly stipulates zero
units for that rejected A attempt; these are not prices, billing or usage from
a real provider.

The locally observed pinned native default affinity behavior is the regression:
after successful fallback to B on turn 3, Bifrost's session affinity reorders
the configured A/B chain. The two scripted recommendations differ, but the
actually served routes and fixture costs match:

| Script at the decision seam | Recommended pair, t1–t5 | Actual served pair, t1–t5 | Physical attempts | Fixture units |
| --- | --- | --- | --- | --- |
| Stay | A,A,A,B,B | A,A,B,B,B | 6 | 12 |
| Switch recommendation | A,A,A,A,A | A,A,B,B,B | 6 | 12 |

Every successful result requires an observed local A429 followed by B200 on
turn 3, full exact grant throughout, a stable opaque session and distinct
decision IDs, ordered physical POST receipts, provider send completion,
the actual buffered response's marker and native provider/model/fallback
headers. It also requires one physical B200 on turns 4–5 in **both** arms,
including A recommendation versus B first attempt in the switch arm. A
stipulated actual switch-back to A would have cost 14 units; that is the
counterfactual offline expectation, **not** what this native default-affinity
test observes. The regression fails if a future pinned build changes that
behavior, rather than silently assuming recommendation equals execution.
No affinity is disabled, no authorization scope is changed and no provider
credentials or real traffic are used. Scripted choices are controlled
interventions at the decision seam, not the unchanged router policy.

Offline receipt-validator controls (also run in the pinned integration CI):

```sh
python3 -B integrations/bifrost/quota_affinity_smoke.py --self-test
```

For the native regression, build the ABI-matched host/plugin using the pinned
release above, independently record both SHA-256 digests, then enter a fresh
private Linux network namespace containing only usable loopback, as for the
optional telemetry witness. Run:

```sh
timeout -k 10s 165s python3 -B integrations/bifrost/quota_affinity_smoke.py \
  --bifrost "$BIFROST_BIN" --bifrost-sha256 "$BIFROST_SHA256" \
  --plugin "$PLUGIN_BIN" --plugin-sha256 "$PLUGIN_SHA256"
```

It refuses non-loopback interfaces/routes, unusable loopback and mismatched
binary digests. The required original full-host workflow and prior smoke
groups are unchanged; this native phase is optional and does not assume
hosted runners support a private loopback namespace.

A separate `--baseline` run can exercise the unchanged actual Python CLI
with the same symbolic model and more expensive A (synthetic cost factors
3 vs 2). It records actual recommendations, attempts and deliveries without
assuming A is initially chosen. In the original local observation B was
recommended and served on all five turns (10 stipulated units); that is
**not** a matched A lead-in and does not establish automatic re-entry or
quota learning. The adapter remains decision-only. Neither witness is a
production fallback policy recommendation, real cost/quality measurement,
provider quota detector or authoritative final delivery receipt.

## Configuration

1. Start the existing Python or Node sidecar on a trusted network, with a randomly generated high-entropy bearer token from your secret manager. For a local development instance, for example, run `python -m llmrouter serve --host 127.0.0.1 --port 8787 --token "$LLMROUTER_TOKEN"`. Consult the sidecar's deployment security (including the visibility of process arguments). Supply the same secret via the **Bifrost process environment**, not JSON. Also provision a **different** private identity key in `LLMROUTER_ID_KEY`: 32 cryptographically random bytes encoded as standard Base64 (for example, generate separately using `openssl rand -base64 32` and keep it in your secret manager). All plugin replicas should use the same identity key for stable opaque namespaces; rotating it resets those namespaces. This key is never sent to the sidecar or used as the sidecar bearer token.
2. Configure concrete deployments on Bifrost first. Install the plugin using a compatible dynamic-plugin build and enable a configuration store. Add the following object to Bifrost's `plugins` array; replace model names with the deployment IDs that actually correspond to the router's model-class price/quality cards:

```json
{
  "name": "llmrouter",
  "enabled": true,
  "path": "/absolute/path/llmrouter.so",
  "placement": "builtin",
  "order": 4,
  "config": {
    "endpoint": "http://127.0.0.1:8787/decide",
    "token_env": "LLMROUTER_TOKEN",
    "identity_key_env": "LLMROUTER_ID_KEY",
    "virtual_model": "llmrouter-auto",
    "timeout_ms": 300,
    "require_exact_pairs": false,
    "deployments": [
      {
        "backend_id": "openai",
        "model_id": "gpt-frontier-class",
        "provider": "openai",
        "model": "replace-with-verified-provider-model"
      },
      {
        "backend_id": "anthropic",
        "model_id": "claude-sonnet-class",
        "provider": "anthropic",
        "model": "replace-with-verified-provider-model"
      }
    ]
  }
}
```

Only literal-loopback plaintext HTTP (or HTTPS with normal certificate verification) is allowed for the configured endpoint. Redirects and ambient forward proxies are disabled. A 1 MiB cap applies to both decision requests and responses; the default timeout is 300 ms (configurable 1–5000 ms) and inherits the gateway's context deadline. The token must be nonempty. Treat the plugin and sidecar as part of the same trusted infrastructure because normalized text prompts are sent to the sidecar. The plugin does not log prompt data, sidecar bodies or tokens. Configure Bifrost's own content logging and any sidecar traces according to your privacy policy.

**Ordering is important.** In the pinned transport source, governance is builtin order 4, routing is order 5, custom plugins are registered after built-ins, and equal order uses stable registration order. The example places this plugin just after governance, before routing and model-catalog resolution. Verify that order in the running gateway. The grant must already be resolved; if it is not, the plugin denies the virtual route. Reserve the alias exclusively for this plugin (no matching concrete provider model, no competing routing rule/semantic rewrite for the alias). Do not use `pre_builtin`, which runs before governance.

The secure default requires a resolved Bifrost virtual-key or user grant and filters the deployment mappings through its model/provider permissions, including project identity where present. The selector also respects an upstream provider allowlist if present. An explicit `allow_unscoped: true` setting is solely for an intentionally single-tenant demonstration without presented credentials; never enable it in a shared deployment. Grant, key, budget and rate-limit enforcement remain Bifrost's responsibility. Router costs are estimates, **not authorization or spending limits**. The plugin does not use its budget estimate to overrule Bifrost.

3. Once the plugin is loaded, use the gateway normally:

```sh
curl -sS http://127.0.0.1:8080/v1/chat/completions \
  -H "Content-Type: application/json" \
  -H "x-bf-vk: $BIFROST_VIRTUAL_KEY" \
  -H "x-bf-session-id: my-conversation-123" \
  -d '{"model":"llmrouter-auto","messages":[{"role":"user","content":"Hello"}]}'
```

Before enabling user traffic, exercise the reserved alias with a mock local provider and a scoped virtual key. Check that a permitted concrete provider/model executes, explicit models are untouched, streaming is handled by Bifrost, and a wrong/absent sidecar response or a disallowed deployment produces **no upstream attempt**. Health-check the loaded plugin and never register a real provider model named `llmrouter-auto`. Bifrost may return its own unresolved-provider error before the per-attempt guard runs; a failed routing decision is not guaranteed to have a particular HTTP status.

## Behavior and limits

- One authenticated decision POST per virtual request. No provider URLs, credentials, or routing fallback chain are accepted from the sidecar; only a known pair in the deployment table can select a concrete route. The adapter requires a one-to-one symbolic pair to concrete provider/model table; duplicate concrete mappings (including case variants), wildcard IDs, and invalid decisions are rejected. Tenant/project, session and request IDs are domain-separated HMACs using the independent identity secret. Only Bifrost's active, explicit or harness-supplied session ID participates in affinity; absent or opted-out sessions receive a fresh cryptographically random identifier, so independent identical prompts never share a v1 sticky session. Raw session IDs are never sent to the sidecar; prompt contents are never used to invent a session ID.
- Legacy mode (the default) sends v1 `constraints.allowed_models`, which filters symbolic models, **not individual backend/model pairs**. If the sidecar returns a disallowed pair sharing an allowed model class, the adapter rejects it. This may reject requests for which a second admissible pair exists; it is safer than executing an unauthorized provider. For sidecars that implement exact pair filtering, set `require_exact_pairs: true`. This adds `constraints.allowed_pairs` with the locally authorized symbolic pairs. The **same successful decision response** must include the exact comma-delimited token `allowed_pairs_v1` in `X-LLMRouter-Capabilities`; otherwise the request is denied, with no retry in legacy mode. The adapter always locally checks the selected pair, even with proof. There is no additional health-check round trip and no separate-replica capability race. An old replica may still process/record the decision, but it cannot cause an upstream provider call through this plugin. Use strict mode once the sidecar deployment supports the additive pair-filter capability; no assumption of support is made by default.
- A routing failure marks the request denied before returning. Bifrost's `PreRequestHook` error is advisory rather than rejecting, so a `PreLLMHook` guard prevents any resulting upstream attempt and disables fallbacks for a denied request. After success, any later attempt (including gateway-chosen fallback) must remain within the pre-approved mappings, current grant and current provider allowlist. Bifrost remains the authoritative final governor.
- This first slice supports normalized, simple text chat and chat streaming requests only. Multimodal inputs, tool history/tools, non-chat calls, raw passthrough, safeguard calls, competing routing rules, direct provider credentials, and caller-supplied fallbacks for the alias are not supported. In particular, the plugin refuses direct-key requests before selection: otherwise a caller-supplied provider credential could be sent to whichever provider the router chooses. Use an explicit provider/model for direct-key requests. No request input or generation settings are replaced.
- The alias selects from text messages; it does not match deployments on tool support, structured output, reasoning controls, or inference region. Use an **explicit provider/model** for MCP servers, skill containers, server-side tool invocations, JSON/schema response formats, reasoning/task budgets, or an inference region. These requests are rejected before a sidecar decision, rather than being routed to a provider that may ignore the setting. Ordinary text-generation controls (for example temperature, top-p, output token limit, and stop sequences), explicit `{"type":"text"}`, and chat streaming still work without rewriting the request.
- The prototype consumes `/decide` with the legacy or negotiated exact-pair request contract only; it neither applies the decision's per-breakpoint TTL settings nor reports usage or actual provider outcomes. The sidecar records its predicted route/pinning, not necessarily Bifrost's actual executed route. Do not advertise actual cache savings solely from these decisions.

### Why the adapter does not finalize delivery

The pinned Bifrost transport runs [buffered post/header hooks before response serialization](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/handlers/middlewares.go#L1164-L1178); its [stream-chunk hooks precede writes](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/schemas/plugin.go#L404-L419). The streaming reader's [one-event buffer](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/lib/streamreader.go#L44-L69) makes a successful [send](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/lib/streamreader.go#L104-L120) an enqueue, including the [terminal marker](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/lib/streamreader.go#L148-L152); [Done](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/lib/streamreader.go#L233-L237) only closes the producer channel. Bifrost's [pinned fasthttp v1.74.0 dependency](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/go.mod#L42) [closes the body stream after writing, even on success](https://github.com/valyala/fasthttp/blob/17ba63c6627f56fd77bd54a6ccd51f2e550fc231/http.go#L2346-L2395). Its [ordinary Close call does not receive the write error](https://github.com/valyala/fasthttp/blob/17ba63c6627f56fd77bd54a6ccd51f2e550fc231/http.go#L2229-L2243), and Bifrost's [reader Close](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/lib/streamreader.go#L72-L83) merely signals closure. A successful server flush, terminal marker, trace or absence of disconnect is not evidence that the consuming application accepted the result. These are pinned source-level observations, not a new delivery test.

Keep the adapter decision-only until [#73](https://github.com/AnshRoshan/llmrouter/issues/73)'s proof gate is met. Start with an opt-in private, authenticated consuming application that verifies the actual authorized attempt and explicitly accepts the complete buffered result before sending a scoped, immutable final receipt. Retry the same receipt without another model dispatch; missing acknowledgement stays unfinalized until expiry. Streaming needs equivalent protocol-specific completion and host acceptance evidence, never just an SSE marker or EOF.

### Provider cache identity is not the same as a model route

A concrete Bifrost provider/model is only the **routing target**. It does not ensure that requests use the same API key, account, deployment region or provider cache scope. Do not map separate llmrouter backends to the same target and label them as different cache domains. Configure separate concrete Bifrost providers for genuinely distinct deployment/region pools when applicable and make sure the price/model classes correspond to those deployments.

The pinned Bifrost release has [native session affinity](https://github.com/maximhq/bifrost/blob/transports/v2.9.2/docs/providers/session-affinity.mdx). Use a stable session ID (e.g. `x-bf-session-id`) across conversation turns, leave affinity enabled, and ensure the gateway's binding store is available for the relevant instances. The release's native key-affinity code reuses a previously served key only when it remains eligible, and only reorders providers already in the gateway's route chain. Session bindings are recorded after a served request; failures, key removal, quota/region changes, TTL expiry, and concurrent first requests can change the actual cache identity. The adapter honors `x-bf-session-affinity: off` by treating the request as non-sticky on the sidecar too.

Bifrost also supports [native API-key ID/name selection](https://github.com/maximhq/bifrost/blob/transports/v2.9.2/docs/providers/request-options.mdx#api-key-selection). A pin must be present in the selected provider's eligible pool and is not automatically carried to fallback providers. The adapter does not synthesize key IDs, mutate gateway affinity, bypass key pools, or force credentials on the selected deployment; operators should use native governance and explicit routes where a key/region must be fixed. These are supported upstream mechanisms, not deployment behaviors verified by this prototype. Until actual provider attempts and cache counters come back through an outcome contract, cache economics remain a prediction.

No mandatory Python/Node dependencies, sidecar wire changes, or new gateway service are introduced.
