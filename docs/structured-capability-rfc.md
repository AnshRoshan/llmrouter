# Scoped structured-output capability planning (RFC for #120)

**Status:** proposed, not an implemented gateway feature. Evidence checked against
LLM Router main `e773b992e131055d0cbd6e05f42f3bb07787bf86` and the Bifrost
host revision already pinned in [the real-host workflow](../.github/workflows/bifrost-host-smoke.yml),
`8dd4e5ce78e8571546a0020561ae66b141cc4ceb` (transports v2.9.2 / core v1.21.0).

## What is already shipped, and the actual gap

[#99](https://github.com/AnshRoshan/llmrouter/issues/99) intentionally made
`llmrouter-auto` decline non-text response formats, rather than silently
schedule a request whose requirements it cannot represent. Explicit routes
bypass the plugin. The real-host smoke checks a JSON-object alias rejection
and explicit-route preservation. Keep this safe default.
[#105](https://github.com/AnshRoshan/llmrouter/issues/105) already checks
exact candidate pairs in offline evaluations; reuse that mechanism.

The current [request parsers](../llmrouter/src/llmrouter/types.py) and
[Node equivalent](../npm/llmrouter/src/types.ts) do not expose response
format or requested output reserve. Fleet v1/v2 contain model-level tool,
vision and context-window capabilities, with v2 exact-pair pricing only.
They cannot distinguish structured-output capability of two deployments
of one symbolic model. The policy filters model capabilities and permitted
pairs, not response-format contracts. This is an unsupported capability,
not a claim that the existing Bifrost rejection is broken.

**Executed synthetic reproduction:** use one model `fixture-model`
(context 10,000, quality .8, latency prior 120 ms, input/output $1/Mtok)
on `plain-only` (cost multiplier .1) and `structured` (multiplier 1),
both explicitly authorized. Both actual Python and committed compiled
JavaScript engines at the revision above select `plain-only`. Adding
an OpenAI-shaped `response_format: {"type":"json_schema",...}` and
`max_completion_tokens: 20000` to that ordinary request payload changes
neither parsed routing inputs nor decision. This direct SDK diagnostic is
not a supported structured-output wire field. Narrowing the existing
`constraints.allowed_pairs` to just `fixture-model@structured` makes
both engines select exactly that pair; an explicitly empty set abstains.
Also, `max_latency_ms: 1` does not turn the estimate of 120 ms into a
hard SLO. No external provider was contacted.

Reproduce the pair mechanism in existing tests/fixtures (read the actual
candidate list, not just the selected model); the first structured fixture
should preserve this result through the native host, not invent a second
routing algorithm.

## Ordinary SDK vision eligibility (bounded existing-content fix)

The existing top-level image check does not inspect a standard typed
`tool_result` content array. A synthetic SDK conversation with a tool call
and an image returned inside its typed result formerly kept a cheaper
text-only model eligible, including when it was the only explicitly allowed
pair. The same image as a top-level block excluded that model. These are
decision-only fixtures using declared model capabilities, not proof that any
gateway or execution adapter dispatches or supports the image.

The hard candidate gate now also recognizes the existing `image` and
`image_url` discriminators within explicitly typed result-content arrays
(including nested arrays and the existing typed result wrappers). It walks
only those array structures and the recognized wrappers, honors
`content` before `output`, and does not inspect arbitrary literal object
properties or tool-call arguments. A direct typed object as the result's
content is not newly classified as media by this array-only gate, and
`input_image`, other modality aliases and raw structured response formats
are not newly gated or supported. Their capability/identity contract is
separate; this is not universal modality recognition. The iterative structural
scan visits all recognized slots, even after finding media, and budgets every
array occurrence (including shared references) at 10 Mi slots per scan on the
scale of the existing request limit. Traversed cycles, over-budget structures
and inconsistent direct-SDK sequence lengths/iterations are refused rather
than guessing compatibility. It checks before and again after the workload
resolver, before scoring/estimation; later request fields and SDK callbacks
must remain stable. This is not general validation of arbitrary custom or
cyclic SDK graphs, a new depth limit, or provider media validation.

The additional gate only excludes models that already declare no vision
support; it cannot add a route outside the host's exact eligible pairs or
prove a provider capability. An empty compatible pool abstains. Existing
public image-presence, workload inference, quality features, token
estimation, checkpoint formats and legacy/canonical session and invalidator
identities are deliberately unchanged. Consequently a nested image is not
new cache-locality evidence or a new cache-identity invalidator under this
patch; a future identity/feature contract change would need a separately
reviewed migration. The native Bifrost structured/tool/multimodal alias
limitations in this RFC are unchanged.

The paired decision SDK fixture is exercised by
`llmrouter/tests/test_nested_vision_eligibility.py` and
`npm/llmrouter/test/nested-vision-eligibility.test.mjs`, including ordinary
and canonical detached scoring, warm forced eligibility, exact-pair and
model-only refusal, unchanged public identity/feature controls, literal
structured results that must not be mistaken for provider media, bounded
structural rejection after finding an image, and a resolver adding an image
before the hard gate.

## Why an ordinary “supports schema” flag is insufficient

The pinned Bifrost source deliberately stores response-format objects as
[`json.RawMessage`](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/schemas/chatcompletions.go#L334-L349).
Decoding and re-encoding the schema as a generic object can change property
order, round an integer above 2^53, or turn a numeric literal such as
`1.0` into `1`. The pinned
[OpenAI converter regression](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/providers/openai/responseformatordering_test.go#L97-L112)
checks exact schema bytes after inbound parsing and outbound conversion.

There is an adverse path within that same converter. Its
[DeepSeek conversion](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/providers/openai/chat.go#L562-L601)
intentionally lowers `json_schema` into `json_object` and adds a
schema-as-prompt instruction. The model catalog's schema capability may
still be true, reflecting JSON mode. The pinned
[converter tests](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/providers/openai/chat_test.go#L3257-L3291)
assert the downgrade, including inserted prompt text. Its
[custom-provider tests](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/providers/openai/chat_test.go#L3352-L3370)
distinguish custom OpenAI-base preservation from custom DeepSeek-base
lowering. A provider's name, model name or generic catalog flag cannot
establish the required native serialization contract.

**Executed upstream converter evidence:** using an official checksum-verified
Go 1.27.4 toolchain, the pinned Bifrost source (tree
`ce46208c31b8cb25943f848036b626c17256db8f`) was tested with
`go test -p=3 -c -mod=readonly` in the upstream core module. The compiled
test binary ran twice in a clean environment and private network namespace
with no external route or provider calls. Six top-level tests and six
scope subtests passed: the OpenAI schema key-order, deterministic ordering
and verbatim-byte regressions, the DeepSeek downgrade and no-system-prompt
regressions, and the JSON-schema downgrade-scope regression. They confirm
schema byte identity including `9007199254740993` and `1.0`, deterministic
ordering, DeepSeek's lowered format and inserted instruction without
mutating the caller's request, and distinct custom OpenAI/DeepSeek base
behavior (including unchanged JSON-object control). These are actual
pinned **converter tests**, not execution of the llmrouter plugin in the
ABI-matched native host. They prove neither a real gateway dispatch nor
configuration stability, actual upstream model acceptance or generated
schema conformance.

## Remaining host-boundary evidence

The [native explicit-route witness in #179](https://github.com/AnshRoshan/llmrouter/pull/179)
ran the pinned ABI-matched Bifrost host, actual configured Python CLI and
fixed single-key loopback targets. For a valid unique response-format field,
the legacy alias refused a schema before a sidecar or inference POST; an
explicit compatible OpenAI-base route forwarded the minified schema bytes
exactly. That establishes explicit bypass, **not** opt-in structured routing.

**Raw ingress ambiguity (executed negative diagnostic).** On the same
pinned host, six synthetic bodies each had two decoded
`response_format` members, one text and one schema, with literal or escaped
key spellings and both orders. With text first, all three alias requests
returned 200 after one sidecar and one authorized mock inference POST carrying
only text; with schema first, all three hit the existing format rejection
(400, no sidecar or inference POST). All six corresponding explicit-route
controls forwarded only the first format, preserving exact schema bytes
when it was first. These are malformed ambiguous bodies, not supported
structured requests. This is a real loss of raw-ingress evidence, not a
failure of the unique-schema explicit-route witness. It agrees with
[the pinned parser's single `gjson` lookup](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/schemas/chatcompletions.go#L334-L350).

The [HTTP transport pre-hook](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/handlers/middlewares.go#L1105-L1164)
can access a [copy of a buffered body](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/handlers/middlewares.go#L1486-L1535)
before normalization. This alone proves neither original ingress nor
authenticated access. In pinned OSS, the
[inference auth middleware passes through to downstream governance](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/handlers/middlewares.go#L2096-L2112);
the [resolved virtual-key identity](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/plugins/governance/store.go#L1784-L1815)
is established later. Also, pre-auth middleware
[copies user values into fasthttp](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/handlers/middlewares.go#L1091-L1097),
but the next transport hook uses a
[fresh context](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/transports/bifrost-http/handlers/middlewares.go#L1428-L1429)
whose [Value lookup intentionally does not read pooled fasthttp parents](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/schemas/context.go#L447-L475).

**Separate scratch-only negative host evidence:** a native test plugin
requiring the resolved synthetic virtual-key identity at the transport
pre-hook refused a valid unique text alias with 400
(`fixture_identity_unverified`); a negative-only variant checking a
request-local pre-auth body HMAC first refused the same valid input with
400 (`fixture_checkpoint_missing`). Both had zero sidecar or mock
inference POSTs; the unchanged #179 unique-schema control passed separately.
No raw body or digest was logged or sent to the sidecar by these plugins.
Local diagnostic log SHA256s, respectively:
`0335c224736f39e03295fdd8b62883a9d4e37c7651aa1e6e0adac9626af224bc`,
`25e23df63538d2f743093740fb6aa073d38b1cc06462fd7e88aed071579b7f11`.
These observations are not a working ingress guard, verified
body-mutation detection or host authorization.

A future host must prove trusted hook ordering, carry a request-local
uniqueness observation across the actual ingress/authorization lifecycle,
bind it to the normalized format, and revalidate after possible rewrites.
Decline if the body was skipped, mutated without provable correspondence,
or came from another unverified ingress. Do not bypass pooled-context
lifetime guards, substitute a caller header/global request-ID map for
trusted handoff, or retain/forward raw prompts or schema as routing metadata.

To reproduce the historical negative diagnostic (optional, **not default
CI**), use the exact reviewed #179 smoke fixture in its source checkout
(SHA256 `bd2a10939df04a411d7e92595ff44a799ee5d73212a8d68492519ad587b94bf9`)
and trusted ABI-matched Go 1.27.4 builds from the pinned workflow below.
Run after #179 lands, or point to its reviewed checkout. On Linux, in a
disposable private network namespace and clean environment, use synthetic
inputs only; the script checks there is only loopback, enables it, and
checks input digests. Record the SHA256 digests of your own verified builds;
digest equality does not establish provenance.
This is network isolation, not a complete sandbox for untrusted executables.

```sh
# Absolute paths: trusted builds, exact #179 smoke file in checkout,
# and a new private temporary directory ($PRIVATE_TMP).
PYTHON=$(command -v python3)
timeout -k 10s 240s unshare --user --map-root-user --net env -i \
  HOME="$PRIVATE_TMP" TMPDIR="$PRIVATE_TMP" PATH=/usr/bin:/bin \
  "$PYTHON" -B integrations/bifrost/diagnose_duplicate_format.py \
  --bifrost "$BIFROST" --bifrost-sha256 "$BIFROST_SHA256" \
  --plugin "$PLUGIN" --plugin-sha256 "$PLUGIN_SHA256" \
  --fixture "$SMOKE_179"
```

The diagnostic deliberately exits **3** when the known 12-request gap is
reproduced; other outcomes are not proof that it was fixed. Future positive
acceptance must instead refuse every ambiguous alias input before either
sidecar or inference POST, prove the actual refusal reason, and preserve
ordinary text and explicit-route controls.

## Implemented offline declaration compatibility preflight

The source-checkout `llmrouter/scripts/structured_capability_preflight.py`
implements **only an offline exact-pair compatibility subset** of milestone 1
below. It does not enable structured routing, change any SDK/HTTP request or
fleet schema, prove native ingress or authorization, or accept the structured
response format/schema itself. An operator supplies two local, separately
byte-pinned artifacts:

- `llmrouter-host-structured-capabilities-v1`: explicit exact-pair
  `model_id`, `backend_id`, concrete `provider_id`, `provider_model`, and
  separate `json_object` / `json_schema_passthrough` verdicts
  (`supported`, `unsupported`, or `unknown`) on each row;
- `llmrouter-host-pair-snapshot-v1`: an independently declared list of
  already-authorized exact pairs with the same four identities. The
  compatibility catalog is **not** a source of authorized pairs.

Both snapshots have the same explicit evidence class (`synthetic` or
`operator_declared`), `config_generation_sha256`, and UTC half-open review
intervals (`valid_from_utc`, `valid_until_utc`). Identifiers must be bounded
opaque names, not URLs, secrets or credentials. The operator supplies the
independently expected configuration-generation digest, requested capability
and review instant. Every known input pair must have identical concrete
identities in both snapshots; a disagreement or generation mismatch rejects
the whole preflight. Only declared `supported` input pairs survive.
Unknown, unsupported and unlisted pairs are reported separately as
excluded; catalog-only pairs cannot enter the result. A missing verdict,
unknown property, duplicate decoded property/pair, mixed evidence class,
invalid date or an instant outside either declared interval is refused.
The tool reads only its pinned regular files (each at most 1 MiB, 4,096 rows)
and does not write or dispatch anything.

Run the **invented** fixture from the checkout root:

```sh
python -ISB llmrouter/scripts/structured_capability_preflight.py \
  --manifest integrations/fixtures/structured-capabilities.synthetic.json \
  --manifest-sha256 5b93af48a97c814bb3d200d97bdb427fa7f454f057506042e87c00ee39ba912f \
  --pair-snapshot integrations/fixtures/structured-pairs.synthetic.json \
  --pair-snapshot-sha256 cfbdbcec517882fc2eb876d7735ba30993ffee9ee449d2dd4fbc56a7450bd02a \
  --expected-generation-sha256 a108baeb29749e50bae8bf860ff33183811873b63d4c00a482c183dd473ed8bb \
  --at 2026-01-15T00:00:00Z \
  --require json_schema_passthrough
```

The candidate subset is only `fixture-chat@local-alternate`; the cheaper
`local-primary` has unknown schema passthrough, and the catalog's even
cheaper `local-denied` is outside the supplied pair snapshot. Re-run with
`--require json_object` to obtain only `local-primary`. The same provider
identifier labels the first two deployments, demonstrating why brand
inference cannot replace a known exact-pair verdict. Exit 0 reports a
nonempty `candidate_pairs` subset; exit 3 reports an empty subset with
explicit exclusions; exit 2 produces no report for malformed, conflicting,
expired or mismatched inputs. None of these exit codes is permission to
execute a structured request. The report includes both input digests and
the earliest declared review endpoint.

```sh
python -ISB -m unittest discover -s llmrouter/tests -p test_structured_capability_preflight.py
# With the Python package installed and Node SDK built, from the root:
python -B llmrouter/scripts/structured_capability_preflight_parity.py
```

The parity command uses the same invented fleet and both actual
**decision-only** CLI evaluators. A full two-pair control selects the cheaper
primary; the object/schema subsets each yield exactly their single declared
pair, with no new candidate. Neither CLI is sent a structured-format payload
or schema. Independent tests verify malformed and expired declarations,
exact identity mismatches, unknowns and pins; the parity command also runs in
the existing core CI. This is a fixture-scoped compatibility calculation,
not evidence that any provider accepts a schema or that a gateway forwards
one verbatim.

Matching byte pins establish only the exact local snapshots reviewed.
Matching *declared* generation digests do not prove actual live host
configuration, authorized access, the real converter generation at dispatch,
provenance, or whether the operator selected the actual current instant.
Review intervals are declarations, not a server-enforced expiry check.
Do not wire this tool into dispatch, use its output as an authorization grant,
or treat its result as a solution to the raw-ingress or queued-configuration
blockers described above. Native structured auto-routing remains unsupported;
the remaining host-boundary milestones below are still necessary.

## Narrow first vertical slice (proposed)

1. Add a separate, versioned, opt-in **host-side** capability declaration,
   not new fields to the existing fleet v1/v2, pricing model or HTTP decision
   schema. Represent exact symbolic pair + concrete provider/model identity,
   separate known/unsupported/unknown verdicts for `json_object` and
   `json_schema_passthrough`, and a trusted immutable host configuration
   generation. Missing or unknown support never authorizes a target. The host
   must attest actual endpoint/configuration support for the documented
   normalized chat envelope; no inference from provider brand or prices.
2. Only recognize a bounded, unambiguous normalized non-stream chat response
   format. In the first slice allow exactly the JSON-object wrapper, or a
   documented JSON-schema envelope containing an opaque raw schema object,
   bounded name and explicit strict setting. Reject malformed/duplicate or
   unsupported envelopes, unknown wrapper/extra control combinations, typed
   maps lacking exact raw schema representation, and the already unsupported
   tools, multimodal, reasoning/region or passthrough cases. Detect duplicate
   keys at every nested level of the retained raw format/schema by comparing
   decoded JSON member names, including escaped spellings; do not rebuild
   the nested schema. The upstream normalized object alone cannot reveal a
   duplicate top-level `response_format` erased during ingress parsing.
   Require trusted raw-ingress evidence that there was exactly one
   unambiguous format member and that it corresponds to the retained raw
   object, including escaped-name duplicates. If that evidence cannot be
   established, decline before sidecar or provider dispatch. Leave schema-dialect
   acceptance and actual generated-output validation to the gateway/provider;
   do not imply OpenAI-compatible transport means every schema is supported.
3. Intersect the independently authorized Bifrost grant, provider allowlist
   and declared exact capability pairs **before** submitting the existing
   `/decide` request. Require the existing exact-pair mode and the successful
   response's `allowed_pairs_v1` capability. No model-only fallback. An
   empty set declines before the sidecar or provider is called. Revalidate
   the intended request requirement and actual permitted target on every
   subsequent attempt, including late narrowing/fallback. Do not send the
   raw schema to the sidecar, place it in routing traces, generate a prompt
   instruction, or change the original request's parameters.
4. Restrict the initial demonstrated path to a native OpenAI-compatible
   buffered chat converter whose exact schema forwarding and config binding
   have been verified. Start the fixture with fixed host config, exactly
   one provider key and one endpoint per symbolic route. Explicitly disable
   or reject native retry/fallback/key rotation, response-cache hits, target
   substitution and request-rewriting plugins; check actual arrival counts,
   rather than inferring a single dispatch from the final result. Turn off router session
   affinity for these structured trials (the existing independent random
   sidecar session path), because current invalidator fingerprints do not
   represent response-format/rendered-prefix effects. Do not imply observed
   cache locality or final delivery.

**Configuration drift is a real blocker for a general production promise.**
Pinned `tryRequest` runs
[PreLLMHook before enqueue](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/bifrost.go#L6648-L6706);
the worker stamps the actual
[base-provider type after dequeue](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/bifrost.go#L8503-L8510).
Moreover, the pinned core can
[replace a closing queue with its updated provider queue after the prehook](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/bifrost.go#L6706-L6728)
without rerunning the prehook. Thus a prehook alone cannot prove the actual
converter generation, even if it checks the pair. This is source-level
evidence, not an executed configuration-race test. A production adapter
must use a host-enforced immutable configuration binding (including queued
attempts across updates), or a verified last-dispatch guard. Merely copying a
generation label into plugin config does not establish that binding.
Reject unknown/changed generation, unresolved custom base, late
request/target mutation or conflicting plugins. If the pinned host cannot
provide this seam, keep custom/structured auto-routing disabled in production;
the fixed-configuration fixture is still worthwhile. Do not expand this
slice into a replacement gateway or trusted remote telemetry API.

## Acceptance through the real pinned host

Build the exact ABI-matched Bifrost host and plugin from the existing
[workflow](../.github/workflows/bifrost-host-smoke.yml), in an isolated
network environment using only loopback providers and fixture keys. Run
the upstream pinned converter checks where the Go toolchain is available:

```sh
# In the pinned upstream core module, not the llmrouter repository:
go test -mod=readonly ./providers/openai -run 'TestResponseFormatSchemaBytesReachOpenAIVerbatim|TestToOpenAIChatRequest_DeepSeekDowngradesJSONSchema|TestToOpenAIChatRequest_JSONSchemaDowngradeScope'
```

Extend the existing `integrations/bifrost/smoke_bifrost.py` host journey,
with three concrete test targets under the same symbolic model: cheaper
JSON-object-only/unknown, known exact-schema passthrough, and a denied or
lowering target. No external calls, production prompts or real credentials.

| Controlled request/config | Required actual witness |
| --- | --- |
| Legacy text, structured opt-in absent | Prior text routing behavior; non-text alias still declines. |
| Opt-in valid schema; cheap incompatible/unknown route and authorized known passthrough route | Existing exact-pair request includes only known authorized compatible target; actual HTTP 200 from that loopback target, exactly one arrival, no other provider arrival. |
| Explicit `json_object` | Exact JSON-object capability considered separately; never substitute it for a schema passthrough requirement. |
| Schema forwarding | Send an invented, minified schema with deliberately ordered properties (e.g. `z` then `a`), integer `9007199254740993`, and literal `1.0` (same numeric-fidelity principle as upstream [schema fixture](https://github.com/maximhq/bifrost/blob/8dd4e5ce78e8571546a0020561ae66b141cc4ceb/core/internal/schemaorder/schemaorder.go#L91-L105)). Capture bounded raw provider POST bytes in the fixture; extract the original and forwarded schema slices using a JSON-aware raw scanner. Assert byte equality of this minified schema object, correct name/strict wrapper and property order, exact numeric lexemes, and unchanged original messages. Do not compare only parsed JSON values or reserialize either schema. Add a unique synthetic schema-only description marker; verify it appears in provider bytes but nowhere in the sidecar request payload or routing trace. This minified fixture invariant is not a blanket assertion about preserving arbitrary surrounding whitespace or alternative escape spellings. |
| Duplicate or ambiguous JSON | Raw HTTP ingress containing repeated `response_format` or its escaped alias `response_\u0066ormat`, even if normalization leaves a single value; nested format/schema objects containing duplicate decoded keys (e.g. `type` and `\u0074ype`). Reject before sidecar/provider dispatch. If the trusted ingress evidence is unavailable, do not assume the normalized form proves uniqueness. |
| Malformed envelope, unsupported shape, no known authorized pair, missing exact-pair proof, forged/out-of-pool decision | Decline before provider dispatch, with no sidecar call when eligibility is empty, no model-only downgrade. |
| Configured target changes to custom DeepSeek base or config-generation binding disappears | Deny before dispatch; never accept `json_object` substitution or added instruction as schema passthrough. Verify with actual pinned custom-base behavior, not a fabricated capability flag. If the host cannot prove config stability/last-dispatch checking, leave that path unsupported. |
| Retry, fallback, cache, key rotation, late provider/format rewrite or substitution | No unsupported or additional pair dispatched; this single-key/single-endpoint fixed-config fixture disables or rejects these paths. Assert exactly one provider arrival for an admitted success and zero extra arrivals on negative controls; reject drift or demonstrate a verified guard covering the actual attempt. |
| Explicit compatible and explicit DeepSeek routes | Plugin bypass remains identical to the gateway's existing explicit-route behavior. OpenAI path preserves original schema; DeepSeek's native lowering behavior remains visible and is not advertised as exact passthrough by llmrouter. |

Use the same exact-pair fixtures with the actual Python and Node sidecars.
Assert unchanged schema bytes only in the loopback provider's raw capture,
not in sidecar messages. A 200 here proves request/route behavior only, not
generated schema conformance, production quality, savings, or a latency
SLO. Additional trusted input/output token reserves, hard planning
abstention and comparable latency constraints belong to later #120
slices; do not silently reinterpret existing `max_latency_ms` or change
legacy context-headroom or budget behavior.
